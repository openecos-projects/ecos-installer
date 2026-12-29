# SPDX-License-Identifier: Apache-2.0
"""Unit and mock-HTTP integration tests for direct CNB Release OpenAPI adapter."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import cnb_api  # noqa: E402


class MockCnbState:
    def __init__(self, expected_token: str, repo: str = "ecoslab/ecos-installer") -> None:
        self.expected_token = expected_token
        self.repo = repo
        self.releases: dict[str, dict] = {}
        self.staged: dict[str, bytes] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.next_rel_id = 100
        self.next_asset_id = 500


def make_handler(state: MockCnbState, base_url_box: list[str]):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization")
            if auth != f"Bearer {state.expected_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"message":"unauthorized"}')
                return False
            return True

        def _send_json(self, code: int, payload: object | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if payload is not None:
                self.wfile.write(json.dumps(payload).encode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            state.requests.append(("GET", parsed.path, dict(self.headers)))
            if not self._check_auth():
                return
            prefix = f"/{state.repo}/-/releases/tags/"
            if parsed.path.startswith(prefix):
                tag = parsed.path[len(prefix) :]
                rel = state.releases.get(tag)
                if rel is None:
                    self._send_json(404, {"message": "not found"})
                else:
                    self._send_json(200, rel)
                return
            self._send_json(404, {"message": "unknown path"})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw.decode("utf-8")) if raw else None
            state.requests.append(
                ("POST", self.path, {"headers": dict(self.headers), "body": body})
            )
            if not self._check_auth():
                return

            if parsed.path == f"/{state.repo}/-/releases":
                tag = body["tag_name"]
                if tag in state.releases:
                    self._send_json(409, {"message": "exists"})
                    return
                state.next_rel_id += 1
                rel = {
                    "id": str(state.next_rel_id),
                    "tag_name": tag,
                    "name": body["name"],
                    "prerelease": body["prerelease"],
                    "make_latest": body["make_latest"],
                    "target_commitish": body["target_commitish"],
                    "assets": [],
                }
                state.releases[tag] = rel
                self._send_json(201, rel)
                return

            if parsed.path.endswith("/asset-upload-url"):
                parts = parsed.path.split("/")
                rel_id = parts[-2]
                name = body["asset_name"]
                token = f"tok-{rel_id}-{name}"
                self._send_json(
                    201,
                    {
                        "expires_in_sec": 3600,
                        "upload_url": f"{base_url_box[0]}/cos-upload/{token}/{name}?sig=abc",
                        "verify_url": f"{base_url_box[0]}/{state.repo}/-/releases/{rel_id}/asset-upload-confirmation/{token}/{name}",
                    },
                )
                return

            if "/asset-upload-confirmation/" in parsed.path:
                qs = parse_qs(parsed.query)
                if qs.get("ttl") != ["0"]:
                    self._send_json(400, {"message": "missing ttl=0"})
                    return
                before, after = parsed.path.split("/asset-upload-confirmation/", 1)
                rel_id = before.rsplit("/", 1)[-1]
                token, name = after.split("/", 1)
                data = state.staged.get(f"{token}/{name}")
                if data is None:
                    self._send_json(404, {"message": "missing staged upload"})
                    return
                for rel in state.releases.values():
                    if rel["id"] == rel_id:
                        state.next_asset_id += 1
                        rel["assets"].append(
                            {
                                "id": str(state.next_asset_id),
                                "name": name,
                                "size": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                            }
                        )
                        self._send_json(200, {"status": "confirmed"})
                        return
                self._send_json(404, {"message": "release not found"})
                return

            self._send_json(404, {"message": "unknown POST"})

        def do_PUT(self) -> None:
            parsed = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length)
            state.requests.append(("PUT", parsed.path, dict(self.headers)))
            # Presigned object storage MUST NOT receive CNB Bearer auth.
            if self.headers.get("Authorization") is not None:
                self._send_json(400, {"message": "unexpected Authorization on presigned URL"})
                return
            prefix = "/cos-upload/"
            if not parsed.path.startswith(prefix):
                self._send_json(404, {"message": "bad upload path"})
                return
            key = parsed.path[len(prefix) :]
            state.staged[key] = data
            self.send_response(200)
            self.end_headers()

        def do_DELETE(self) -> None:
            parsed = urlsplit(self.path)
            state.requests.append(("DELETE", parsed.path, dict(self.headers)))
            if not self._check_auth():
                return
            if "/assets/" in parsed.path:
                before, asset_id = parsed.path.split("/assets/", 1)
                rel_id = before.rsplit("/", 1)[-1]
                for rel in state.releases.values():
                    if rel["id"] == rel_id:
                        orig = len(rel["assets"])
                        rel["assets"] = [a for a in rel["assets"] if a["id"] != asset_id]
                        self.send_response(204 if len(rel["assets"]) < orig else 404)
                        self.end_headers()
                        return
                self.send_response(404)
                self.end_headers()
                return
            prefix = f"/{state.repo}/-/releases/"
            if parsed.path.startswith(prefix):
                rel_id = parsed.path[len(prefix) :]
                for tag, rel in list(state.releases.items()):
                    if rel["id"] == rel_id:
                        del state.releases[tag]
                        self.send_response(204)
                        self.end_headers()
                        return
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    return Handler


class CnbOpenApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = MockCnbState("secret-cnb-token")
        self.base_url_box = [""]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.state, self.base_url_box)
        )
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"
        self.base_url_box[0] = self.base_url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _client(self) -> cnb_api.CnbReleaseClient:
        return cnb_api.CnbReleaseClient(
            token="secret-cnb-token",
            repo="ecoslab/ecos-installer",
            api_base=self.base_url,
            target_commitish="main",
            allow_insecure_local=True,
        )

    def test_upload_creates_release_streams_without_auth_and_confirms(self) -> None:
        payload = b"ecos-exact-bytes-" * 2000
        digest = hashlib.sha256(payload).hexdigest()
        key = f"sha256-{digest}/ecc-cli-linux-x86_64.tar.gz"
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "ecc-cli-linux-x86_64.tar.gz"
            f.write_bytes(payload)
            uploaded = self._client().upload_object(key, f)
            self.assertTrue(uploaded)
            # Second upload for same immutable key must be a no-op without overwrite.
            uploaded_again = self._client().upload_object(key, f)
            self.assertFalse(uploaded_again)

        rel = self.state.releases[f"sha256-{digest}"]
        self.assertEqual(rel["make_latest"], "false")
        self.assertTrue(rel["prerelease"])
        self.assertEqual(rel["target_commitish"], "main")
        self.assertEqual(len(rel["assets"]), 1)
        self.assertEqual(rel["assets"][0]["sha256"], digest)
        self.assertEqual(rel["assets"][0]["size"], len(payload))

        # Verify request contract: overwrite=False, ttl=0, PUT has no Authorization header.
        post_upload = [
            r for r in self.state.requests if r[0] == "POST" and r[1].endswith("/asset-upload-url")
        ]
        self.assertEqual(len(post_upload), 1)
        self.assertEqual(post_upload[0][2]["body"]["overwrite"], False)
        self.assertEqual(post_upload[0][2]["body"]["ttl"], 0)
        puts = [r for r in self.state.requests if r[0] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertNotIn("Authorization", puts[0][2])

    def test_delete_removes_asset_and_empty_release_but_keeps_shared_release(self) -> None:
        digest = "a" * 64
        key1 = f"sha256-{digest}/one.tar.gz"
        key2 = f"sha256-{digest}/two.tar.gz"
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "one.tar.gz"
            f2 = Path(td) / "two.tar.gz"
            f1.write_bytes(b"payload-one")
            f2.write_bytes(b"payload-two")
            client = self._client()
            self.assertTrue(client.upload_object(key1, f1))
            self.assertTrue(client.upload_object(key2, f2))
            self.assertEqual(len(self.state.releases[f"sha256-{digest}"]["assets"]), 2)

            # Deleting one asset must leave the release and the other asset intact.
            self.assertTrue(client.delete_object(key1))
            self.assertIn(f"sha256-{digest}", self.state.releases)
            self.assertEqual(len(self.state.releases[f"sha256-{digest}"]["assets"]), 1)

            # Deleting the final asset also cleans up the empty sha256-* release.
            self.assertTrue(client.delete_object(key2))
            self.assertNotIn(f"sha256-{digest}", self.state.releases)

            # Repeating delete on a missing tag is idempotent.
            self.assertFalse(client.delete_object(key2))

    def test_transfer_sh_invokes_direct_cnb_openapi_when_gateway_unset(self) -> None:
        payload = b"transfer-sh-direct-cnb"
        digest = hashlib.sha256(payload).hexdigest()
        key = f"sha256-{digest}/kepler.tar.gz"
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "kepler.tar.gz"
            f.write_bytes(payload)
            env = {
                "PATH": os.environ["PATH"],
                "CNB_TOKEN": "secret-cnb-token",
                "CNB_REPO": "ecoslab/ecos-installer",
                "CNB_API_BASE": self.base_url,
                "CNB_ALLOW_INSECURE_TEST": "1",
            }
            subprocess.check_call(
                ["bash", str(SCRIPTS / "transfer.sh"), "cn-cnb", key, str(f)], env=env
            )
            self.assertIn(f"sha256-{digest}", self.state.releases)
            subprocess.check_call(
                ["bash", str(SCRIPTS / "transfer.sh"), "delete-cnb", key, ""], env=env
            )
            self.assertNotIn(f"sha256-{digest}", self.state.releases)

    def test_validation_rejects_bad_keys_and_non_https(self) -> None:
        with self.assertRaises(ValueError):
            cnb_api.parse_object_key("v1/objects/not-a-tag/file.tar.gz")
        with self.assertRaises(ValueError):
            cnb_api.parse_object_key("sha256-" + "0" * 64 + "/../escape.tar.gz")
        with self.assertRaises(ValueError):
            cnb_api.validate_url("http://api.cnb.cool")
        with self.assertRaises(ValueError):
            cnb_api.validate_repo("../evil")


if __name__ == "__main__":
    unittest.main()
