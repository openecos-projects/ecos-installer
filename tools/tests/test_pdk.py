import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pdk-tiering"))
import build_9t_tiers as tiers
import ecos_archive as archive

TOOLS = Path(tiers.__file__).parent


class IdentityTests(unittest.TestCase):
    def test_canonical_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "a/z").write_bytes(b"x")
            (root / "a!").symlink_to("a/z")
            for marker in archive.MARKERS:
                (root / marker).touch()
            content = hashlib.sha256(b"x").hexdigest()
            records = [
                ("D", "a", "0755", "0", ""),
                ("L", "a!", "0777", "a/z", ""),
                ("F", "a/z", "0644", "1", content),
            ]
            data = "".join("\0".join(row) + "\n" for row in records).encode()
            self.assertEqual(
                archive.tree_digest(root, archive.entries(root)), hashlib.sha256(data).hexdigest()
            )

    def test_chunk_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bytes"
            chunk = b"a" * 8388608
            for tail in (b"", b"xyz"):
                path.write_bytes(chunk + tail)
                meta = archive.archive_meta(path)
                self.assertEqual(meta["chunk_size"], 8388608)
                self.assertEqual(
                    meta["chunk_sha256s"],
                    [hashlib.sha256(b).hexdigest() for b in (chunk, tail) if b],
                )
                self.assertEqual(meta["archive_sha256"], hashlib.sha256(chunk + tail).hexdigest())


class PdkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "result"
        self.files = self.root / "release-files.sha256"
        groups, ccs = tiers.layout()
        self.paths = [path for group in groups.values() for path in group]
        extras = [path for group in ccs.values() for path in group["files"]]
        for name in self.paths:
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(name)
        self.files.write_text(
            "".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n" for n in self.paths + extras)
        )
        sources = {name for group in groups.values() for name in group.values()}
        sources.update(item["archive_name"] for item in ccs.values())
        (self.root / "release-assets.sha256").write_text(
            "".join("b" * 64 + f"  {n}\n" for n in sources)
        )

    def build(self, *options):
        return subprocess.run(
            [
                sys.executable,
                TOOLS / "build_9t_tiers.py",
                self.root,
                self.out,
                "--license",
                "Apache-2.0",
                "--mirror",
                "cn-oss",
                "https://example.org",
                *options,
            ],
            capture_output=True,
            text=True,
        )

    def split_manifests(self):
        directory = self.root / "sha256"
        directory.mkdir()
        for kind, ccs_kind in (("files", "files"), ("assets", "archives")):
            original = self.root / f"release-{kind}.sha256"
            lines = original.read_text().splitlines(keepends=True)
            (directory / original.name).write_text(
                "".join(line for line in lines if "_ccs" not in line)
            )
            (directory / f"release-ccs-lib-{ccs_kind}.sha256").write_text(
                "".join(line for line in lines if "_ccs" in line)
            )
            original.unlink()
        return directory

    def test_exact_tiers_and_snapshot(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_tiers(self.root)

    def test_split_tiers_and_pinned_manifests(self):
        directory = self.split_manifests()
        pins = []
        for name in ("release-files", "release-ccs-lib-files"):
            path = directory / f"{name}.sha256"
            pins.extend([f"--{name}-sha256", hashlib.sha256(path.read_bytes()).hexdigest()])
        result = self.build(*pins)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_tiers(directory)

    def check_tiers(self, directory):
        data = json.loads((self.out / "snapshot-fragment.json").read_bytes())
        profiles = data["pdk_profiles"]
        self.assertEqual(
            [len(profiles[f"ics55-9t-{p}"]) for p in ("lite", "standard", "full", "ccs")],
            [3, 4, 5, 9],
        )
        self.assertEqual(profiles["ics55-9t-standard"], profiles["ics55-9t-full"][:-1])
        self.assertEqual(data["compatibility"]["default_pdk_profile"], "ics55-9t-standard")
        provenance = json.loads((self.out / "provenance.json").read_bytes())
        self.assertEqual(
            {k: v for k, v in provenance.items() if k.endswith("_sha256")},
            {
                path.name.replace("-", "_").replace(".", "_"): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in directory.glob("release-*.sha256")
            },
        )
        self.assertEqual(set(profiles["ics55-9t-ccs"]), set(provenance["ccs"]))
        self.assertEqual(sum(len(g["files"]) for g in provenance["ccs"].values()), 48)
        self.assertEqual(len(provenance["sources"]), 16)
        seen = set()
        for key, count in (("gds", 5), ("nldm-core", 9), ("nldm-sta", 6), ("nldm-extra", 33)):
            component = data["components"]["pdk_pkg:ics55-9t-" + key]
            path = self.out / component["archive_name"]
            self.assertIn(component["archive_sha256"], component["mirrors"][0]["url"])
            self.assertEqual(
                component["chunk_sha256s"], [hashlib.sha256(path.read_bytes()).hexdigest()]
            )
            with tarfile.open(path) as tar:
                names = {m.name for m in tar if m.isfile()}
                self.assertEqual(len(names), count)
                self.assertTrue(seen.isdisjoint(names))
                seen.update(names)
                for m in tar:
                    self.assertEqual(m.mode, 0o555 if m.isdir() else 0o444)
                self.assertEqual(tar.getnames(), sorted(tar.getnames()))
                for name in names:
                    self.assertEqual(tar.extractfile(name).read(), name.encode())
                    if key != "gds":
                        corner = "_".join(Path(name).name.split("_")[2:5])
                        if corner in {"ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c"}:
                            self.assertEqual(key, "nldm-core")
                        elif corner in {"ss_v1p08_-40c", "ff_v1p32_125c"}:
                            self.assertEqual(key, "nldm-sta")
                        else:
                            self.assertEqual(key, "nldm-extra")
            self.assertEqual(
                component["tree_sha256"], archive.tree_digest(self.root, names, readonly=True)
            )
        self.assertEqual(seen, set(self.paths))

    def test_split_pin_rejects_manifest_tampering(self):
        directory = self.split_manifests()
        for name in ("release-files", "release-ccs-lib-files"):
            with self.subTest(name=name):
                path = directory / f"{name}.sha256"
                original = path.read_bytes()
                pin = hashlib.sha256(original).hexdigest()
                path.write_bytes(b"0" * 64 + original[64:])
                result = self.build(f"--{name}-sha256", pin)
                self.assertIn(f"SHA_MISMATCH: {path.name}", result.stderr)
                self.assertFalse(self.out.exists())
                path.write_bytes(original)

    def test_ccs_pin_requires_split_layout(self):
        result = self.build("--release-ccs-lib-files-sha256", "0" * 64)
        self.assertIn("ValueError: --release-ccs-lib-files-sha256 requires split", result.stderr)
        self.assertFalse(self.out.exists())

    def test_invalid_split_manifests(self):
        directory = self.split_manifests()
        for kind, ccs_kind in (("files", "files"), ("assets", "archives")):
            with self.subTest(kind=kind):
                base = directory / f"release-{kind}.sha256"
                legacy = self.root / base.name
                legacy.write_bytes(base.read_bytes())
                self.assertIn("ambiguous", self.build().stderr)
                legacy.unlink()
                ccs = directory / f"release-ccs-lib-{ccs_kind}.sha256"
                original = ccs.read_bytes()
                ccs.write_bytes(original + base.read_bytes())
                self.assertIn("duplicate PDK checksum", self.build().stderr)
                ccs.unlink()
                self.assertIn("missing PDK manifest", self.build().stderr)
                ccs.write_bytes(original)
                self.assertFalse(self.out.exists())

    def test_fragment_passes_release_gate_with_artifacts(self):
        result = self.build("--third-party-notices", "THIRD_PARTY_NOTICES")
        self.assertEqual(result.returncode, 0, result.stderr)
        subprocess.run(
            [
                sys.executable,
                TOOLS.parent / "ci-size-gate.py",
                self.out / "snapshot-fragment.json",
                "--artifacts",
                self.out,
            ],
            check=True,
        )

    def test_bad_release_is_never_published(self):
        good = self.files.read_text()
        for bad in (
            "0" * 64 + good[64:],
            good + good.splitlines(True)[0],
            good.split("\n", 1)[1],
            good.replace("IP/IO/", "../IO/", 1),
            good.replace("ff_v1p1_", "ff_v1p9_", 1),
        ):
            with self.subTest(bad=bad[:90]):
                self.files.write_text(bad)
                self.assertNotEqual(self.build().returncode, 0)
                self.assertFalse(self.out.exists())
        self.files.write_text(good)
        path = self.root / self.paths[-1]
        path.write_bytes(b"corrupt")
        self.assertIn("SHA_MISMATCH", self.build().stderr)
        self.assertFalse(self.out.exists())
        path.unlink()
        path.mkdir()
        self.assertIn("expected regular release file", self.build().stderr)
        path.rmdir()
        path.symlink_to(self.files)
        self.assertNotEqual(self.build().returncode, 0)

    def test_pinned_manifest_rejects_coordinated_changes(self):
        pin = hashlib.sha256(self.files.read_bytes()).hexdigest()
        path = self.root / self.paths[0]
        old = hashlib.sha256(path.read_bytes()).hexdigest()
        path.write_bytes(b"changed")
        self.files.write_text(
            self.files.read_text().replace(old, hashlib.sha256(b"changed").hexdigest())
        )
        self.assertIn(
            "SHA_MISMATCH: release-files", self.build("--release-files-sha256", pin).stderr
        )
        self.assertFalse(self.out.exists())

    @unittest.skipUnless(
        all(shutil.which(c) for c in ("zstd", "xz", "bzip2")), "needs benchmark executables"
    )
    def test_roundtrip_benchmark(self):
        subprocess.run(
            [
                sys.executable,
                TOOLS / "benchmark_compression.py",
                self.root / self.paths[0],
                self.out,
            ],
            check=True,
        )
        results = json.loads((self.out / "benchmark.json").read_bytes())["results"]
        self.assertEqual(
            [r["format"] for r in results],
            ["tar.bz2", "tar.zst -3", "tar.zst -10", "tar.zst -19", "tar.xz"],
        )
        for row in results:
            self.assertGreater(row["size"], 0)
            self.assertIn(row["format"], (self.out / "benchmark.md").read_text())
