"""Exact-byte objects, normalized archive trees, anonymous regional publication gate."""

import hashlib
import http.client
import posixpath
import re
import ssl
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

CHUNK = 8 * 1024**2
TRANSFER = Path(__file__).with_name("transfer.sh")
USER_AGENT = "ecos-installer/1.0"
TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
READBACK_HTTP_CODES = TRANSIENT_HTTP_CODES | {404}
FETCH_DELAYS = (1, 2, 4, 8)
READBACK_DELAYS = (1, 2, 4, 8, 15, 20, 30, 30, 30, 30, 30)
sleep = time.sleep


def hash_stream(src, dest=None):
    sha, chunks, size = hashlib.sha256(), [], 0
    while block := src.read(CHUNK):
        sha.update(block)
        chunks.append(hashlib.sha256(block).hexdigest())
        size += len(block)
        if dest is not None:
            dest.write(block)
    return {
        "archive_sha256": sha.hexdigest(),
        "size": size,
        "chunk_size": CHUNK,
        "chunk_sha256s": chunks,
    }


def check(actual, expected):
    for field in ("archive_sha256", "size", "chunk_size", "chunk_sha256s"):
        if field in expected and actual[field] != expected[field]:
            raise ValueError(f"{field} mismatch for {expected.get('archive_name', 'archive')}")
    if not actual["size"]:
        raise ValueError("empty archive")


def https(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.hostname == "api.github.com"
    ):
        raise ValueError(f"expected static HTTPS URL: {url}")
    return url


class _LocalOutputError(Exception):
    """Keep filesystem timeouts and connection errors out of transport retries."""


def _local_output(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except OSError as exc:
        raise _LocalOutputError() from exc


class _LocalWriter:
    def __init__(self, dest):
        self.dest = dest

    def write(self, block):
        return _local_output(self.dest.write, block)


def _is_retryable(error, http_codes):
    if isinstance(error, HTTPError):
        return error.code in http_codes
    return isinstance(
        error, (URLError, TimeoutError, ConnectionError, ssl.SSLError, http.client.HTTPException)
    )


def _retry(url, attempt, http_codes, delays, sleep=None):
    sleep_fn = sleep if sleep is not None else globals()["sleep"]
    for delay in (*delays, None):
        try:
            return attempt()
        except _LocalOutputError as error:
            raise error.__cause__ from None
        except Exception as error:
            if delay is None or not _is_retryable(error, http_codes):
                raise
            print(f"Retrying {url} in {delay}s ({error!r})", file=sys.stderr, flush=True)
        sleep_fn(delay)


def _fetch_once(url, expected, output=None):
    # No auth headers, token helpers, cookies or GitHub API.
    request = Request(https(url), headers={"User-Agent": USER_AGENT})
    dest = None
    try:
        with urlopen(request, timeout=120) as response:
            https(response.geturl())
            if response.status != 200:
                raise ValueError("expected complete response")
            headers = getattr(response, "headers", None)
            content_length = headers.get("Content-Length") if headers is not None else None
            if output is None:
                actual = hash_stream(response)
            else:
                dest = _local_output(output.open, "wb")
                try:
                    actual = hash_stream(response, _LocalWriter(dest))
                finally:
                    _local_output(dest.close)
        if content_length is not None:
            length = content_length.strip()
            if length.isdigit() and actual["size"] < int(length):
                raise http.client.IncompleteRead(b"", int(length) - actual["size"])
        check(actual, expected)
    except BaseException:
        if dest is not None:
            _local_output(output.unlink, missing_ok=True)
        raise
    return actual


def fetch(url, expected, output=None):
    return _retry(
        url, lambda: _fetch_once(url, expected, output), TRANSIENT_HTTP_CODES, FETCH_DELAYS
    )


_DEFAULT_FETCH = fetch


def readback(url, expected, *, fetcher=None, delays=READBACK_DELAYS, sleep=None):
    """Allow propagation misses only after transfer, with one shared retry budget."""
    fn = fetch if fetcher is None else fetcher
    if fn is _DEFAULT_FETCH:
        fn = _fetch_once
    return _retry(url, lambda: fn(url, expected), READBACK_HTTP_CODES, delays, sleep)


def relative(name, prefix):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"unsafe member {name}")
    if prefix and path.parts:
        path = path.relative_to(prefix)
    return path.as_posix()


def tree_hash(archive, prefix="", readonly=False):
    return tree_info(archive, prefix, readonly)[0]


def tree_info(archive, prefix="", readonly=False):
    # Stream the tar once, including implicit parents. Never unpack into the runner.
    entries = {}
    links = {}
    directory = ("D", "0555" if readonly else "0755", "0", "")
    with tarfile.open(archive, "r|*") as tar:
        for member in tar:
            path = relative(member.name, prefix)
            if path == "." and member.isdir():
                continue
            if path == "." or PurePosixPath(path).name in (
                ".ecos-view.json",
                ".ecos-complete.json",
            ):
                raise ValueError(f"reserved member {path}")
            for parent in PurePosixPath(path).parents:
                if str(parent) != "." and entries.setdefault(str(parent), directory) != directory:
                    raise ValueError("non-directory parent")
            if path in entries and not (member.isdir() and entries[path] == directory):
                raise ValueError(f"duplicate member {path}")
            if member.isdir():
                entry = directory
            elif member.issym():
                relative(
                    posixpath.normpath(posixpath.join(posixpath.dirname(path), member.linkname)), ""
                )
                entry = ("L", "0777", member.linkname, "")
            elif member.islnk():
                links[path] = relative(member.linkname, prefix)
                entry = None
            elif member.isfile():
                stream = tar.extractfile(member)
                sha = hashlib.sha256()
                while block := stream.read(1024**2):
                    sha.update(block)
                mode = "0444" if readonly else ("0755" if member.mode & 0o111 else "0644")
                entry = ("F", mode, str(member.size), sha.hexdigest())
            else:
                raise ValueError(f"unsupported member {path}")
            entries[path] = entry
    for path, src in links.items():
        if not entries.get(src) or entries[src][0] != "F":
            raise ValueError("invalid hardlink")
        entries[path] = entries[src]
    if not entries:
        raise ValueError("empty tree")
    tree = hashlib.sha256()
    unpacked_size = 0
    for path, (kind, mode, size, sha) in sorted(entries.items()):
        # ecosup expands hard links as independent files.
        if kind == "F":
            unpacked_size += int(size)
        tree.update((f"{kind}\x00{path}\x00{mode}\x00{size}\x00{sha}" + "\n").encode())
    return tree.hexdigest(), unpacked_size


def object_key(route, component):
    name = component["archive_name"]
    sha = component["archive_sha256"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", name) or not re.fullmatch(
        "[0-9a-f]{64}", sha
    ):
        raise ValueError("invalid object identity")
    key = route.get("object_path", "v1/objects/sha256/{sha256}/{name}").format(
        sha256=sha, name=name
    )
    if relative(key, "") != key or sha not in key or not key.endswith("/" + name):
        raise ValueError("object path must be content addressed")
    return key


def routes(config):
    if config["schema_version"] != 1:
        raise ValueError("unsupported mirror configuration")
    active = {}
    for region in ("cn", "global"):
        for plane in ("control_plane", "data_plane"):
            local = False
            for mid in config["regions"][region][plane]:
                mirror = config["mirrors"][mid]
                https(mirror["base_url"])
                if mirror["enabled"] and mirror["weight"] > 0:
                    local |= mirror["region"] == region
                    if plane == "data_plane":
                        active[mid] = mirror
            if not local:
                raise ValueError(f"no local {region} {plane}")
    return active


def transfer(mid, key, file):
    subprocess.run(["bash", str(TRANSFER), mid, key, str(file)], check=True)


def fetch_origin(mid, key, output):
    subprocess.run(["bash", str(TRANSFER), f"{mid}-get", key, str(output)], check=True)
    with Path(output).open("rb") as src:
        return hash_stream(src)


def exists(mid, key):
    proc = subprocess.run(["bash", str(TRANSFER), f"{mid}-exists", key])
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    raise subprocess.CalledProcessError(proc.returncode, proc.args)


def freeze(component, config, path=None):
    if path is not None:
        with path.open("rb") as f:
            check(hash_stream(f), component)
    result = []
    for mid, route in routes(config).items():
        key = object_key(route, component)
        url = route["base_url"].rstrip("/") + "/" + key
        print(f"Freezing {component['archive_name']} on {mid}", file=sys.stderr, flush=True)
        if mid in ("cn-oss", "global-github") and path is not None:
            # An anonymous miss before upload can cache a 404 at the edge for 4h on
            # Cloudflare R2 (cn-oss) or ~90s on GitHub Releases. Both transfers are idempotent.
            transfer(mid, key, path)
            readback(url, component)
        else:
            try:
                fetch(url, component)
            except HTTPError as error:
                if error.code != 404 or path is None:
                    raise
                transfer(mid, key, path)
                readback(url, component)
        result.append({"mirror_id": mid, "url": url})
    return component | {"mirrors": result}


def prune(snapshots, config, *, quota=100 * 1024**3, keep=14, apply=False):
    """Newest first. Alpha, recent Nightlies and every shared object are protected."""
    active = routes(config)
    cnb = config["mirrors"].get("cn-cnb")
    if cnb is None:
        return []
    https(cnb["base_url"])
    protected = set()
    candidates = {}
    count = 0
    for snap in snapshots:
        nightly = snap["channel"] == "nightly"
        if nightly:
            count += 1
        for obj in snap["components"].values():
            key = object_key(cnb, obj)
            if not nightly or count <= keep:
                protected.add(key)
            if any(m["mirror_id"] == "cn-cnb" for m in obj["mirrors"]):
                candidates.setdefault(key, obj)
    remaining = sum(item["size"] for item in candidates.values())
    if sum(obj["size"] for key, obj in candidates.items() if key in protected) > quota:
        raise ValueError("protected objects exceed CNB quota")
    removed = []
    for key, obj in reversed(candidates.items()):
        if remaining <= quota:
            break
        if key in protected:
            continue
        urls = {m["mirror_id"]: m["url"] for m in obj["mirrors"]}
        if urls["cn-cnb"] != cnb["base_url"].rstrip("/") + "/" + key:
            raise ValueError("CNB object path changed")
        for mid in ("cn-oss", "global-github"):
            if mid not in active:
                raise ValueError(f"inactive historical backup: {mid}")
            expected = active[mid]["base_url"].rstrip("/") + "/" + object_key(active[mid], obj)
            if urls.get(mid) != expected:
                raise ValueError("historical backup missing")
            fetch(expected, obj)
        if apply:
            try:
                fetch(urls["cn-cnb"], obj)
            except HTTPError as err:
                if err.code != 404:
                    raise
            else:
                transfer("delete-cnb", key, "")
        remaining -= obj["size"]
        removed.append(key)
    return removed
