"""Offline checks for the MPC66 bump and publication gate."""

import hashlib
import io
import json
import runpy
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

NIX = Path(__file__).resolve().parents[1]
verify = runpy.run_path(NIX / "tools/mpc-kit-check.py")["verify"]


class MpcKitTest(unittest.TestCase):
    def setUp(self):
        self.entry = json.loads((NIX / "_sources/generated.json").read_text())["mpc-user-kit"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name) / "kit.tar.gz"

    def kit(self, source):
        rev = self.entry["version"]
        member = tarfile.TarInfo(f"mpc-user-kit-{rev}/src/mpc_macro/macro_contract.py")
        member.size = len(source)
        with tarfile.open(self.archive, "w:gz") as kit:
            kit.addfile(member, io.BytesIO(source))
        self.entry["sha256_hex"] = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_automatic_updates_are_pinned(self):
        rules = tomllib.loads((NIX / "toolchain.toml").read_text())["mpc-user-kit"]
        self.assertEqual(rules["src"], {"manual": self.entry["version"]})
        self.assertRegex(self.entry["version"], r"^[0-9a-f]{40}$")
        self.assertNotIn("update_source", rules)

    def test_bump_and_publication_reject_mpc109_even_with_matching_hash(self):
        self.kit(b'IO_WIDTH = 109\nINTERFACE = "mpc109-v1"\n')
        message = "mpc66_v1 requires INTERFACE = 'mpc66-v1', got 'mpc109-v1'"
        with patch("subprocess.check_output", return_value=f"hash\n{self.archive}\n"):
            with self.assertRaisesRegex(ValueError, message):
                verify(self.entry)
        with self.assertRaisesRegex(ValueError, message):
            verify(self.entry, self.archive)

    def test_literal_contract_is_required_and_never_executed(self):
        self.kit(b'INTERFACE = "mpc66-v1"\nraise RuntimeError()\n')
        verify(self.entry, self.archive)
        for source in [
            b'# INTERFACE = "mpc66-v1"\n',
            b'INTERFACE = "mpc66-v1"\nINTERFACE = "mpc109-v1"\n',
            b'INTERFACE = "mpc66-v1"\nIO_WIDTH = 109\n',
        ]:
            with self.subTest(source=source):
                self.kit(source)
                with self.assertRaisesRegex(ValueError, "mpc66_v1 requires"):
                    verify(self.entry, self.archive)

    def test_archive_must_match_published_digest(self):
        self.kit(b'INTERFACE = "mpc66-v1"\n')
        self.entry["sha256_hex"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verify(self.entry, self.archive)
