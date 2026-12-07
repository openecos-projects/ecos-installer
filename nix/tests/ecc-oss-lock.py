"""Exercise ECC's date/digest as a pair, independently of GitHub and the Nix store."""

import base64
import json
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

resolver = runpy.run_path(sys.argv[1])
repo = Path(sys.argv[2])
rules = repo / "nix/toolchain.toml"
seed = json.loads((repo / "nix/_sources/generated.json").read_text())
sha = "4a" * 32
version = "2026-10-14"
ref = "b" * 40
manifest = f'[oss_cad_suite]\nversion = "{version}"\nsha256 = "{sha}"\n'
with tempfile.TemporaryDirectory() as tmp:
    target = Path(tmp) / "generated.json"
    archive = Path(tmp) / "archive"
    archive.write_bytes(b"example")
    seed["ecc"]["version"] = ref
    target.write_text(json.dumps(seed))
    with patch("subprocess.check_output", side_effect=[manifest, f"hash\n{archive}\n"]) as calls:
        resolver["sync"](rules, target)
        assert f"/{ref}/.github/revision.toml" in calls.call_args_list[0].args[0][-1]
        assert calls.call_args_list[1].args[0][-1] == sha
    updated = json.loads(target.read_text())
    suite = updated["oss_cad_suite"]
    assert suite["version"] == version and suite["sha256_hex"] == sha
    assert suite["src"]["sha256"] == "sha256-" + base64.b64encode(bytes.fromhex(sha)).decode()
    assert suite["size"] == archive.stat().st_size
    assert updated | {"oss_cad_suite": seed["oss_cad_suite"]} == seed
    before = target.read_bytes()
    with patch("subprocess.check_output", return_value=manifest):
        resolver["sync"](rules, target, verify_only=True)
    with patch("subprocess.check_output", return_value=manifest.replace(sha, "5a" * 32)):
        try:
            resolver["sync"](rules, target, verify_only=True)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted mismatched release digest")
    assert target.read_bytes() == before
