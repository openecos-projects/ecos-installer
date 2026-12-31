"""Exercise snapshot upload, retry and failure before publishing a registry."""

from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == self.server.fail_once:
            self.server.fail_once = None
            self.send_response(522)
            self.end_headers()
            return
        super().do_GET()

    def log_request(self, code, size=None):
        requests.append((self.command, self.path, int(code)))


requests = []
publish = Path(sys.argv[1]).resolve()
library = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else publish.with_name("r2-lib.sh")
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=temp))
    server.fail_once = None
    Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    archive = root / "upstream.tar.gz"
    archive.write_bytes(b"locked frontend")
    digest = sha256(archive.read_bytes()).hexdigest()
    key = f"v1/objects/sha256/{digest}/frontend-latest.tar.gz"
    snapshots = root / "assets.json"
    snapshots.write_text(
        json.dumps(
            [
                {
                    "key": key,
                    "url": f"{base}/{archive.name}",
                    "sha256": digest,
                    "size": archive.stat().st_size,
                }
            ]
        )
    )
    registry = root / "candidate.json"
    registry.write_text('{"schema_version":2}')
    public = root / "tools/registry.json"
    legacy = root / "tools/assets" / digest / "frontend-latest.tar.gz"
    obj = root / key
    env = {
        **os.environ,
        "FRONTEND_ASSETS": str(snapshots),
        "TOOL_REGISTRY": str(registry),
        "R2_PUBLIC_BASE": base,
        "R2_BUCKET": "local",
        "R2_ENDPOINT": "http://local",
        "R2_ACCESS_KEY_ID": "test",
        "R2_ACCESS_KEY_SECRET": "test",
        "R2_READBACK_DELAYS": "0 0",
        "no_proxy": "127.0.0.1",
    }
    # Mock only origin operations. Even a rejected PUT can have a competing
    # writer, so make matching public bytes available for both failure codes.
    shell = """
    source "$2"
    object_exists() { [[ -f $1 ]]; }
    put_object() {
      mkdir -p "$(dirname "$1")" || return 1
      if [[ $5 == 1 && -e $1 ]]; then return 3; fi
      cp "$2" "$1" || return 1
      if [[ $5 == 1 ]]; then return "$PUT_RC"; fi
    }
    script="$1"
    shift 2
    source "$script"
    """

    def run(put_rc=0):
        return subprocess.run(
            ["bash", "-c", shell, "test", str(publish), str(library)],
            env=env | {"PUT_RC": str(put_rc)},
            cwd=root,
        ).returncode

    assert run() == 0 and public.read_bytes() == registry.read_bytes()
    assert obj.read_bytes() == archive.read_bytes()
    archive.write_bytes(b"upstream moved")
    # A transient edge failure on an existing object must be retried before publication.
    server.fail_once = "/" + key
    before = len(requests)
    assert run() == 0
    assert requests[before:] == [
        ("GET", "/" + key, 522),
        ("GET", "/" + key, 200),
        ("GET", "/tools/registry.json", 200),
    ]
    public.write_bytes(b"previous registry")
    obj.unlink()
    assert run() != 0 and not obj.exists() and public.read_bytes() == b"previous registry"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"locked frontend")
    assert run() == 0 and obj.read_bytes() == legacy.read_bytes()
    assert ("GET", "/" + legacy.relative_to(root).as_posix(), 200) in requests
    assert ("GET", "/" + key, 200) in requests
    public.write_bytes(b"previous registry")
    obj.unlink()
    before = len(requests)
    assert run(1) == 1 and public.read_bytes() == b"previous registry"
    assert not any(path == "/" + key for _, path, _ in requests[before:])
    obj.unlink()
    assert run(3) == 0 and public.read_bytes() == registry.read_bytes()
    registry.write_text(
        json.dumps(
            {
                "tools": [
                    {
                        "cnb_url": f"{base}/{archive.name}",
                        "sha256": digest,
                        "size": legacy.stat().st_size,
                    }
                ]
            }
        )
    )
    public.write_bytes(b"previous registry")
    assert run() != 0 and public.read_bytes() == b"previous registry"
    archive.write_bytes(legacy.read_bytes())
    assert run() == 0
    public.write_bytes(b"previous registry")
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(b"damaged mirror")
    assert run() != 0 and public.read_bytes() == b"previous registry"
    assert not any(method == "GET" and code == 404 for method, _, code in requests), requests
    obj.unlink()
    before = len(requests)
    registry.write_text(
        json.dumps(
            {
                "tools": [
                    {
                        "cnb_url": f"{base}/missing.tar.gz",
                        "sha256": digest,
                        "size": 1,
                    }
                ]
            }
        )
    )
    public.write_bytes(b"previous registry")
    assert run() == 0 and public.read_bytes() == registry.read_bytes()
    assert ("GET", "/missing.tar.gz", 404) in requests[before:]
    server.shutdown()
    server.server_close()
