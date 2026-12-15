import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "slim-yosys"))
import build_slim_yosys as slim
import verify_slim_yosys as verify


class SlimTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / "oss-cad-suite"
        for d in (
            "bin",
            "libexec",
            "lib/tcl8.6",
            "share/yosys/plugins",
            "share/yosys/cmos",
            "private",
        ):
            (self.root / d).mkdir(parents=True)
        for tool in ("yosys", "yosys-abc"):
            path = self.root / "bin" / tool
            path.write_text(
                f'#!/bin/bash\nexec "$root"/lib/ld-test.so "$root"/libexec/{tool} "$@"\n'
            )
            path.chmod(0o755)
        (self.root / "lib/yosys-abc").symlink_to("../bin/yosys-abc")
        (self.root / "lib/libtest.so").symlink_to("libtest.so.1")
        for file in (
            "libexec/yosys",
            "libexec/yosys-abc",
            "libexec/unrelated",
            "lib/ld-test.so",
            "lib/libtest.so.1",
            "private/libslang.so",
            "lib/unrelated.so",
            "share/yosys/plugins/slang.so",
        ):
            (self.root / file).write_bytes(b"\x7fELFfixture")
        for file in ("share/yosys/cmos/map.v", "lib/tcl8.6/init.tcl", "VERSION"):
            (self.root / file).write_text(file)
        self.out = self.work / "out"
        self.out.mkdir()

    @staticmethod
    def readelf(command, **kwargs):
        return {
            "yosys": "[Requesting program interpreter: /lib64/ld-test.so]\n (NEEDED) Shared library: [libtest.so]",
            "slang.so": "(RUNPATH) Library runpath: [$ORIGIN/../../../private]\n(NEEDED) Shared library: [libslang.so]",
            "libslang.so": "(NEEDED) Shared library: [libtest.so]",
        }.get(command[-1].name, "")

    def build(self, source, expected=None):
        with (
            patch.object(subprocess, "check_output", side_effect=self.readelf),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            slim.build(source, self.out, expected)
        return json.loads((self.out / "provenance.json").read_bytes())

    def test_exact_closure_and_archive_reproducibility(self):
        first = self.build(self.root)
        path = self.out / "slim-yosys.tar.gz"
        with tarfile.open(path) as tar:
            names = set(tar.getnames())
            for name in (
                "bin/yosys",
                "bin/yosys-abc",
                "libexec/yosys",
                "libexec/yosys-abc",
                "lib/yosys-abc",
                "lib/ld-test.so",
                "lib/libtest.so",
                "lib/libtest.so.1",
                "private/libslang.so",
                "share/yosys/cmos/map.v",
                "lib/tcl8.6/init.tcl",
            ):
                self.assertIn(name, names)
            self.assertNotIn("libexec/unrelated", names)
            self.assertNotIn("lib/unrelated.so", names)
            self.assertTrue(all((m.uid, m.gid, m.mtime) == (0, 0, 0) for m in tar))
        path.unlink()
        os.utime(self.root / "VERSION", (123, 123))
        src = self.work / "suite.tar.gz"
        with tarfile.open(src, "w:gz") as tar:
            tar.add(self.root, arcname="oss-cad-suite")
        with self.assertRaisesRegex(ValueError, "SHA_MISMATCH"):
            self.build(src, "0" * 64)
        second = self.build(src, slim.sha256(src))
        self.assertEqual(first["component"], second["component"])
        self.assertEqual(second["source_archive_sha256"], slim.sha256(src))

    def test_missing_transitive_elf_and_plugin_fail_closed(self):
        (self.root / "private/libslang.so").unlink()
        with self.assertRaisesRegex(ValueError, "missing suite dependency"):
            self.build(self.root)
        (self.root / "share/yosys/plugins/slang.so").unlink()
        with self.assertRaisesRegex(ValueError, "read_slang"):
            self.build(self.root)

    def test_archive_traversal_rejected(self):
        src = self.work / "bad.tar"
        with tarfile.open(src, "w") as tar:
            tar.addfile(tarfile.TarInfo("../escape"))
        with self.assertRaises(tarfile.FilterError):
            self.build(src)

    def test_clean_environment_and_abc_evidence(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "ok"
            verify.run(self.root, self.work, "yosys", "-V")
            env = run.call_args.kwargs["env"]
            self.assertEqual((env["PATH"], env["LD_LIBRARY_PATH"]), ("", ""))
            self.assertEqual(env["HOME"], str(self.work))
            (self.work / "mapped.v").write_text("netlist")
            with self.assertRaisesRegex(ValueError, "no ABC"):
                verify.synth(self.root, self.work, "smoke")

    @unittest.skipUnless(shutil.which("gcc") and shutil.which("readelf"), "requires gcc/binutils")
    def test_real_dt_needed_and_runpath(self):
        root = self.root
        for target, flags in [
            ("private/libdep.so", []),
            (
                "libexec/app",
                ["-Lprivate", "-Wl,--no-as-needed", "-ldep", "-Wl,-rpath,$ORIGIN/../private"],
            ),
        ]:
            subprocess.run(
                ["gcc", "-shared", "-nostdlib", "-x", "c", "-", "-o", target, *flags],
                cwd=root,
                input=b"int x;",
                check=True,
            )
        selected, graph = slim.closure(root, [root / "libexec/app"])
        self.assertEqual(graph["libexec/app"], ["private/libdep.so"])
        self.assertEqual(len(selected), 2)
