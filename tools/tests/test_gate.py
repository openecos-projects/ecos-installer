import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "ci-size-gate.py"
VALID = dict(
    kind="runtime",
    archive_sha256="a" * 64,
    tree_sha256="b" * 64,
    size=450_000_000,
    license="Apache-2.0",
    source_url="https://example.org/src",
    third_party_notices="THIRD_PARTY_NOTICES",
)


class GateTests(unittest.TestCase):
    def gate(self, data, expected, artifacts=None):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "snapshot.json"
            snapshot.write_text(data if isinstance(data, str) else json.dumps(data))
            command = [sys.executable, GATE, snapshot]
            if artifacts:
                command.extend(["--artifacts", artifacts])
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stderr

    def component(self, expected, **changes):
        return self.gate({"payload": {"components": {"ecc": VALID | changes}}}, expected)

    def test_exact_limit_and_explicit_offline_only(self):
        self.component(0)
        for bad in (450_000_001, 0, -1, True, "5", 3.5):
            self.assertIn("size", self.component(1, size=bad))
        self.component(1, mirrors=[{"size": 450_000_001}])
        self.component(1, kind="offline", size=450_000_001)
        self.component(0, kind="offline_bundle", size=550_000_000)
        self.component(1, kind="offline_bundle", size=550_000_000, license=None)

    def test_gpl_source_required(self):
        for license_id in (
            "GPL-3.0-or-later",
            "MIT AND (GPL-2.0-only OR BSD-2-Clause)",
            "LGPL-2.1-only",
        ):
            args = dict(license=license_id)
            self.assertIn("source_archive_url", self.component(1, **args))
            args["source_archive_url"] = "https://example.org/src.tar.gz"
            self.component(1, **args, source_archive_sha256="A" * 64)
            self.component(0, **args, source_archive_sha256="c" * 64)

    def test_missing_or_invalid(self):
        for key in (
            "archive_sha256",
            "tree_sha256",
            "license",
            "source_url",
            "third_party_notices",
        ):
            self.component(1, **{key: " "})
        self.component(1, archive_sha256="A" * 64)
        self.component(1, license="NOASSERTION")
        self.component(1, source_url="http://")
        self.gate({"components": {}}, 2)
        self.gate('{"components": {}, "components": {}}', 2)
        self.gate({"components": {"ecc": VALID, "bad": {}}}, 1)

    def test_artifact_size_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ecc.tgz"
            path.write_bytes(b"abc")
            sha = hashlib.sha256(b"abc").hexdigest()
            meta = dict(
                VALID,
                size=3,
                archive_name=path.name,
                archive_sha256=sha,
                chunk_size=8388608,
                chunk_sha256s=[sha],
            )
            self.gate({"components": {"ecc": meta}}, 0, tmp)
            path.write_bytes(b"abcd")
            error = self.gate({"components": {"ecc": meta}}, 1, tmp)
            self.assertIn("mismatched archive_sha256", error)
            self.assertIn("mismatched chunk_sha256s", error)
            self.assertIn("mismatched size", error)
