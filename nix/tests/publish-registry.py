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

publish = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=temp)
    )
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
    }
    # Only the authenticated PUT is replaced. Reads exercise the public HTTP path.
    shell = """
    put_object() {
      mkdir -p "$(dirname "$1")" || return 1
      if [[ $5 == 1 && -e $1 ]]; then return 1; fi
      cp "$2" "$1"
    }
    script="$1"
    shift
    source "$script"
    """

    def run():
        return subprocess.run(
            ["bash", "-c", shell, "test", str(publish)], env=env, cwd=root
        ).returncode

    assert run() == 0 and public.read_bytes() == registry.read_bytes()
    assert obj.read_bytes() == archive.read_bytes()
    archive.write_bytes(b"upstream moved")
    assert run() == 0
    public.write_bytes(b"previous registry")
    obj.unlink()
    assert run() != 0 and not obj.exists() and public.read_bytes() == b"previous registry"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"locked frontend")
    assert run() == 0 and obj.read_bytes() == legacy.read_bytes()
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
    server.shutdown()
