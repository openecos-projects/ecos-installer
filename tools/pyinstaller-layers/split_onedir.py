"""Split an ECC PyInstaller onedir without changing its relative paths."""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pdk-tiering"))
from ecos_archive import (
    LIMIT,
    entries,
    json_digest,
    pack,
    staging,
    tree_digest,
    write_json,
)

SCIENTIFIC = (
    "torch",
    "numpy",
    "scipy",
    "pandas",
    "pyarrow",
    "numba",
    "llvmlite",
    "sklearn",
    "scikit_learn",
    "matplotlib",
    "shapely",
    "nvidia",
    "triton",
)
NATIVE = (
    "ecc_tools",
    "ecc-tools",
    "ecc_placeopt",
    "ecc-placeopt",
    "dreamplace",
    "ecc_dreamplace",
    "klayout",
    "thirdparty",
)
APPLICATION = ("chipcompiler", "agent", "docs", "ecc", "worker.py")


def classify(name):
    path = Path(name)
    if name == "ecc":
        return "bootstrap"
    if path.parts[0] != "_internal":
        return "application"
    item = path.parts[1].lower() if len(path.parts) > 1 else ""
    if item.startswith(SCIENTIFIC + ("libarrow", "libparquet", "libscipy")):
        return "scientific-runtime"
    if item.startswith(NATIVE):
        return "native-tools"
    if item.startswith(APPLICATION):
        return "application"
    return "python-runtime"


def package_name(name):
    item = Path(name).parts[1].lower()
    return next((p for p in SCIENTIFIC if item.startswith(p)), "other")


def split(root, out, limit=LIMIT):
    if not (root / "ecc").is_file() or not (root / "_internal").is_dir():
        raise ValueError("expected ecc launcher and _internal/ in onedir")
    groups = defaultdict(list)
    names = sorted(entries(root))
    for name in names:
        path = root / name
        if path.is_symlink():
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"external symlink: {name}")
        elif path.is_dir() and any(path.iterdir()):
            continue  # each archive gets the parent directories it needs
        groups[classify(name)].append(name)
    components = {}
    layers = []

    def emit(key, files):
        archive = out / f"{key}.tar.gz"
        meta = pack(root, files, archive)
        if meta["size"] <= limit:
            components[key] = dict(meta, kind="runtime")
            layers.append(dict(id=key, tree_sha256=meta["tree_sha256"], dest="."))
            return
        archive.unlink()
        if not key.startswith("ecc-scientific-runtime") or len(files) == 1:
            raise ValueError(f"{key} exceeds {limit} bytes: {files[0]}")
        if key == "ecc-scientific-runtime":
            packages = defaultdict(list)
            for name in files:
                packages[package_name(name)].append(name)
            for pkg, subset in sorted(packages.items()):
                emit(f"{key}-{pkg}", subset)
        else:
            mid = len(files) // 2
            emit(f"{key}-1", files[:mid])
            emit(f"{key}-2", files[mid:])

    for key, files in sorted(groups.items()):
        emit("ecc-" + key, files)
    view = dict(schema_version=1, kind="runtime", pdk_profile=None, layers=layers)
    manifest = dict(
        view=view,
        view_sha256=json_digest(view),
        components=components,
        tree_sha256=tree_digest(root, names),
    )
    write_json(out / "view.json", manifest)
    return manifest


def report(manifest, previous):
    old = {m["archive_sha256"] for m in previous.get("components", {}).values()}
    delta = 0
    for name, meta in manifest["components"].items():
        reused = meta["archive_sha256"] in old
        print(name, meta["size"], "reused" if reused else "new")
        if not reused:
            delta += meta["size"]
    print(f"download bytes: {delta}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--previous", type=Path, help="previous view.json for delta analysis")
    args = parser.parse_args()
    previous = json.loads(args.previous.read_bytes()) if args.previous else {}
    if args.output.resolve().is_relative_to(args.root.resolve()):
        parser.error("output must be outside the source tree")
    with staging(args.output) as out:
        report(split(args.root, out), previous)
