#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Direct CNB Release OpenAPI adapter for content-addressed ECOS objects.

Implements the official CNB OpenAPI (https://api.cnb.cool/swagger.json)
two-step release asset upload and cleanup workflow without requiring a custom
write gateway:

1. GET  /{repo}/-/releases/tags/{tag}
2. POST /{repo}/-/releases                                 (if release missing)
3. POST /{repo}/-/releases/{id}/asset-upload-url           (overwrite=false, ttl=0)
4. PUT  <presigned upload_url>                             (streaming, no Bearer header)
5. POST <verify_url>?ttl=0                                 (with Bearer token)

Required CNB access token scope: ``repo-release:rw``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import ssl
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ACCEPT_CNB = "application/vnd.cnb.api+json"
DEFAULT_API_BASE = "https://api.cnb.cool"
DEFAULT_REPO = "ecoslab/ecos-installer"
DEFAULT_COMMITISH = "main"
STREAM_CHUNK_BYTES = 1024 * 1024

KEY_RE = re.compile(r"^(sha256-[0-9a-f]{64})/([a-zA-Z0-9][a-zA-Z0-9._+-]*)$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+$")


class CnbApiError(RuntimeError):
    """Raised when a CNB OpenAPI call fails."""


def parse_object_key(key: str) -> tuple[str, str]:
    match = KEY_RE.fullmatch(key)
    if not match:
        raise ValueError(f"invalid content-addressed CNB object key: {key!r}")
    return match.group(1), match.group(2)


def validate_repo(repo: str) -> str:
    cleaned = repo.strip("/")
    if not REPO_RE.fullmatch(cleaned) or ".." in cleaned.split("/"):
        raise ValueError(f"invalid CNB repository slug: {repo!r}")
    return cleaned


def validate_url(url: str, *, allow_insecure_local: bool = False) -> str:
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"invalid CNB URL: {url!r}")
    if parsed.scheme == "https":
        return url
    if (
        allow_insecure_local
        and parsed.scheme == "http"
        and parsed.hostname in ("127.0.0.1", "localhost")
    ):
        return url
    raise ValueError(f"expected HTTPS URL: {url!r}")


def ensure_query_param(url: str, name: str, value: str) -> str:
    parsed = urlsplit(url)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    if any(k == name for k, _ in params):
        return url
    params.append((name, value))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(params), parsed.fragment)
    )


class CnbReleaseClient:
    """Minimal stdlib client for CNB Release OpenAPI."""

    def __init__(
        self,
        *,
        token: str,
        repo: str = DEFAULT_REPO,
        api_base: str = DEFAULT_API_BASE,
        target_commitish: str = DEFAULT_COMMITISH,
        timeout: int = 120,
        allow_insecure_local: bool = False,
    ) -> None:
        if not token:
            raise ValueError("CNB_TOKEN is required")
        self.token = token
        self.repo = validate_repo(repo)
        self.api_base = validate_url(
            api_base.rstrip("/"), allow_insecure_local=allow_insecure_local
        )
        self.target_commitish = target_commitish or DEFAULT_COMMITISH
        self.timeout = timeout
        self.allow_insecure_local = allow_insecure_local

    def _api_url(self, suffix: str) -> str:
        encoded_repo = "/".join(quote(part, safe="") for part in self.repo.split("/"))
        return f"{self.api_base}/{encoded_repo}{suffix}"

    def _request_json(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None = None,
        *,
        ok_statuses: tuple[int, ...] = (200,),
        allow_404: bool = False,
    ) -> tuple[int, Any]:
        validate_url(url, allow_insecure_local=self.allow_insecure_local)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": ACCEPT_CNB,
            "User-Agent": "ecos-installer/1.0",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read()
        except HTTPError as err:
            if allow_404 and err.code == 404:
                return 404, None
            detail = err.read().decode("utf-8", errors="replace")[:400]
            raise CnbApiError(
                f"CNB API {method} {url} failed with HTTP {err.code}: {detail}"
            ) from err
        if status not in ok_statuses:
            raise CnbApiError(f"CNB API {method} {url} returned unexpected HTTP {status}")
        if not raw:
            return status, None
        try:
            return status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return status, raw.decode("utf-8", errors="replace")

    def get_release_by_tag(self, tag: str) -> dict[str, Any] | None:
        url = self._api_url(f"/-/releases/tags/{quote(tag, safe='')}")
        status, data = self._request_json("GET", url, ok_statuses=(200,), allow_404=True)
        if status == 404:
            return None
        if not isinstance(data, dict) or not data.get("id"):
            raise CnbApiError(f"CNB release response missing id for tag {tag}")
        return data

    def ensure_release(self, tag: str) -> dict[str, Any]:
        existing = self.get_release_by_tag(tag)
        if existing is not None:
            return existing
        url = self._api_url("/-/releases")
        payload = {
            "tag_name": tag,
            "target_commitish": self.target_commitish,
            "name": tag,
            "body": "Immutable ECOS component",
            "draft": False,
            "prerelease": True,
            "make_latest": "false",
        }
        try:
            _, created = self._request_json("POST", url, payload, ok_statuses=(200, 201))
        except CnbApiError:
            # Handle concurrent creation race cleanly by re-reading by tag.
            existing = self.get_release_by_tag(tag)
            if existing is not None:
                return existing
            raise
        if not isinstance(created, dict) or not created.get("id"):
            raise CnbApiError(f"CNB create release response missing id for tag {tag}")
        return created

    def request_asset_upload(self, release_id: str, asset_name: str, size: int) -> tuple[str, str]:
        url = self._api_url(f"/-/releases/{quote(str(release_id), safe='')}/asset-upload-url")
        payload = {
            "asset_name": asset_name,
            "size": size,
            "overwrite": False,
            "ttl": 0,
        }
        _, data = self._request_json("POST", url, payload, ok_statuses=(200, 201))
        if not isinstance(data, dict):
            raise CnbApiError("CNB asset-upload-url response is not a JSON object")
        upload_url = data.get("upload_url")
        verify_url = data.get("verify_url")
        if not isinstance(upload_url, str) or not isinstance(verify_url, str):
            raise CnbApiError("CNB asset-upload-url response missing upload_url or verify_url")
        validate_url(upload_url, allow_insecure_local=self.allow_insecure_local)
        validate_url(verify_url, allow_insecure_local=self.allow_insecure_local)
        return upload_url, verify_url

    def _stream_put_presigned(self, upload_url: str, file_path: Path, size: int) -> None:
        """Stream file bytes to the presigned storage URL without Authorization header."""
        parsed = urlsplit(upload_url)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        conn: http.client.HTTPConnection
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(
                parsed.hostname,
                parsed.port or 443,
                timeout=self.timeout,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(
                parsed.hostname,
                parsed.port or 80,
                timeout=self.timeout,
            )
        try:
            conn.putrequest("PUT", target)
            conn.putheader("User-Agent", "ecos-installer/1.0")
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(size))
            conn.endheaders()
            sent = 0
            with file_path.open("rb") as handle:
                while chunk := handle.read(STREAM_CHUNK_BYTES):
                    conn.send(chunk)
                    sent += len(chunk)
            if sent != size:
                raise CnbApiError(
                    f"file size changed while uploading {file_path}: {sent} != {size}"
                )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")[:400]
            if resp.status not in (200, 201, 204):
                raise CnbApiError(f"presigned PUT failed with HTTP {resp.status}: {body}")
        finally:
            conn.close()

    def confirm_asset_upload(self, verify_url: str) -> None:
        url = ensure_query_param(verify_url, "ttl", "0")
        self._request_json("POST", url, None, ok_statuses=(200, 201, 204))

    def upload_object(self, key: str, file_path: Path) -> bool:
        """Upload a content-addressed object. Returns False when already present."""
        tag, filename = parse_object_key(key)
        if not file_path.is_file():
            raise FileNotFoundError(f"object file not found: {file_path}")
        size = file_path.stat().st_size
        if size <= 0:
            raise ValueError(f"refusing to upload empty file: {file_path}")

        release = self.ensure_release(tag)
        assets = release.get("assets") or []
        if any(isinstance(a, dict) and a.get("name") == filename for a in assets):
            return False

        upload_url, verify_url = self.request_asset_upload(str(release["id"]), filename, size)
        self._stream_put_presigned(upload_url, file_path, size)
        self.confirm_asset_upload(verify_url)
        return True

    def delete_object(self, key: str) -> bool:
        """Delete a content-addressed object and clean up empty sha256-* releases."""
        tag, filename = parse_object_key(key)
        release = self.get_release_by_tag(tag)
        if release is None:
            return False
        release_id = str(release["id"])
        assets = [a for a in (release.get("assets") or []) if isinstance(a, dict)]
        matches = [a for a in assets if a.get("name") == filename and a.get("id") is not None]
        if not matches:
            return False
        for asset in matches:
            asset_url = self._api_url(
                f"/-/releases/{quote(release_id, safe='')}/assets/{quote(str(asset['id']), safe='')}"
            )
            self._request_json("DELETE", asset_url, ok_statuses=(200, 204), allow_404=True)
        if len(matches) == len(assets):
            rel_url = self._api_url(f"/-/releases/{quote(release_id, safe='')}")
            self._request_json("DELETE", rel_url, ok_statuses=(200, 204), allow_404=True)
        return True


def build_client_from_env() -> CnbReleaseClient:
    return CnbReleaseClient(
        token=os.environ.get("CNB_TOKEN", ""),
        repo=os.environ.get("CNB_REPO", DEFAULT_REPO),
        api_base=os.environ.get("CNB_API_BASE", DEFAULT_API_BASE),
        target_commitish=os.environ.get("CNB_TARGET_COMMITISH", DEFAULT_COMMITISH),
        allow_insecure_local=os.environ.get("CNB_ALLOW_INSECURE_TEST", "") == "1",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CNB Release OpenAPI object adapter")
    sub = parser.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("upload", help="Upload an immutable sha256-<digest>/<name> object")
    up.add_argument("key")
    up.add_argument("file", type=Path)
    rm = sub.add_parser("delete", help="Delete a pruned sha256-<digest>/<name> object")
    rm.add_argument("key")
    args = parser.parse_args(argv)

    client = build_client_from_env()
    if args.cmd == "upload":
        client.upload_object(args.key, args.file)
    else:
        client.delete_object(args.key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
