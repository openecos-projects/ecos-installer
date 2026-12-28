import contextlib
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pyinstaller-layers"))
from reassemble_onedir import reassemble, unpack
from split_onedir import split


class OnedirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.root = home / "原始 ecc"
        self.out = home / "layers"
        self.dest = home / "restored"
        self.out.mkdir()
        self.files = {
            "ecc": b"loader",
            "_internal/python/lib.py": b"python",
            "_internal/chipcompiler/worker.py": b"--ecc-worker",
            "_internal/torch/lib/a.so": os.urandom(3000),
            "_internal/pyarrow/b.so": os.urandom(3000),
            "_internal/ecc_tools_bin/bin/tool": b"binary",
        }
        for name, data in self.files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.root / "ecc").chmod(0o751)
        (self.root / "_internal/libfoo.so").symlink_to("torch/lib/a.so")
        (self.root / "_internal/empty").mkdir()

    def test_roundtrip_and_determinism(self):
        meta = split(self.root, self.out)
        self.assertEqual(
            set(meta["components"]),
            {
                "ecc-" + key
                for key in (
                    "bootstrap",
                    "application",
                    "scientific-runtime",
                    "native-tools",
                    "python-runtime",
                )
            },
        )
        expected = json.dumps(meta["view"], sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(meta["view_sha256"], hashlib.sha256(expected).hexdigest())
        self.dest.mkdir()
        os.utime(self.root / "ecc", (5, 5))
        self.assertEqual(meta, split(self.root, self.dest))
        with self.assertRaises(FileExistsError):
            reassemble(self.out, self.dest)
        with contextlib.redirect_stdout(io.StringIO()):
            reassemble(self.out, self.dest / "ecc")
        copy = self.dest / "ecc"
        self.assertTrue((copy / "_internal/empty").is_dir())
        self.assertEqual(os.readlink(copy / "_internal/libfoo.so"), "torch/lib/a.so")
        self.assertEqual((copy / "ecc").stat().st_mode & 0o777, 0o755)
        for name, data in self.files.items():
            self.assertEqual((copy / name).read_bytes(), data)

    def test_placeopt_without_scientific_runtime(self):
        root = self.root.parent / "placeopt"
        files = {
            "ecc": b"loader",
            "_internal/python/lib.py": b"python",
            "_internal/chipcompiler/worker.py": b"worker",
            "_internal/ecc_placeopt/tool.toml": b"manifest",
            "_internal/ecc-placeopt/bin/ecc-placeopt": b"native",
        }
        for name, data in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        meta = split(root, self.out)
        self.assertEqual(
            set(meta["components"]),
            {"ecc-bootstrap", "ecc-application", "ecc-python-runtime", "ecc-native-tools"},
        )
        with tarfile.open(self.out / "ecc-native-tools.tar.gz") as tar:
            self.assertIn("_internal/ecc_placeopt/tool.toml", tar.getnames())
            self.assertIn("_internal/ecc-placeopt/bin/ecc-placeopt", tar.getnames())
        with contextlib.redirect_stdout(io.StringIO()):
            reassemble(self.out, self.dest)
        for name, data in files.items():
            self.assertEqual((self.dest / name).read_bytes(), data)

    def test_oversize_scientific_splits_by_package(self):
        (self.root / "_internal/torch/lib/c.so").write_bytes(os.urandom(3000))
        meta = split(self.root, self.out, limit=4000)
        self.assertIn("ecc-scientific-runtime-torch-1", meta["components"])
        self.assertIn("ecc-scientific-runtime-pyarrow", meta["components"])
        self.assertTrue(all(m["size"] <= 4000 for m in meta["components"].values()))
        with contextlib.redirect_stdout(io.StringIO()):
            reassemble(self.out, self.dest)

    def test_indivisible_file_rejected(self):
        with self.assertRaisesRegex(ValueError, "exceeds"):
            split(self.root, self.out, limit=2000)

    def test_corrupt_view_layer_or_chunk_never_published(self):
        split(self.root, self.out)
        path = self.out / "view.json"
        good = path.read_bytes()
        for key in ("view_sha256", "tree_sha256", "archive_sha256", "chunk_sha256s", "chunk_size"):
            doc = json.loads(good)
            target = doc if key in doc else doc["components"]["ecc-bootstrap"]
            target[key] = "a" * 64
            path.write_text(json.dumps(doc))
            with self.assertRaises(ValueError):
                reassemble(self.out, self.dest)
            self.assertFalse(self.dest.exists())
        path.write_bytes(good)
        with (self.out / "ecc-bootstrap.tar.gz").open("ab") as f:
            f.write(b"extra bytes")
        with self.assertRaisesRegex(ValueError, "archive or chunk"):
            reassemble(self.out, self.dest)
        self.assertFalse(self.dest.exists())

    def test_unsafe_paths_and_layer_collisions(self):
        (self.root / "_internal/bad").symlink_to("../../outside")
        with self.assertRaises(ValueError):
            split(self.root, self.out)
        for name in ("../escape", "/out", "a/../out"):
            archive = self.out / "bad.tar"
            with tarfile.open(archive, "w") as tar:
                tar.addfile(tarfile.TarInfo(name))
            with self.assertRaises(ValueError):
                unpack(archive, self.out)
        with tarfile.open(archive, "w") as tar:
            tar.addfile(tarfile.TarInfo("a"))
            tar.addfile(tarfile.TarInfo("a"))
        with self.assertRaises(ValueError):
            unpack(archive, self.out)
