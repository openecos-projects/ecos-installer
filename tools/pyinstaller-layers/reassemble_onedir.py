"""Check all layer identities and restore an ECC onedir into a fresh directory."""

import argparse
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pdk-tiering"))
from ecos_archive import (
    LIMIT,
    MARKERS,
    archive_meta,
    check_link,
    checked_path,
    entries,
    json_digest,
    staging,
    tree_digest,
)


def unpack(archive, root):
    # Only explicit, previously created directories can be parents. Never
    # follow a link from this or a previous layer while writing a member.
    dirs = {Path(".")}
    names = set()
    with tarfile.open(archive) as tar:
        for member in tar:
            rel = checked_path(member.name)
            if rel.parent not in dirs or member.name in names or rel.name in MARKERS:
                raise ValueError(f"invalid layer member: {member.name}")
            path = root / rel
            if path.is_symlink():
                raise ValueError(f"link collision: {path}")
            if member.isdir():
                path.mkdir(exist_ok=True)
                path.chmod(0o755)
                dirs.add(rel)
            elif member.isreg():
                src = tar.extractfile(member)
                if src is None:
                    raise ValueError(f"invalid regular file: {rel}")
                with src, path.open("xb") as dest:
                    shutil.copyfileobj(src, dest, 1024**2)
                path.chmod(0o755 if member.mode & 0o111 else 0o644)
            elif member.issym():
                check_link(rel, member.linkname)
                path.symlink_to(member.linkname)
            else:
                raise ValueError(f"unsupported layer member: {rel}")
            names.add(member.name)
    return tree_digest(root, names)


def reassemble(source, output):
    manifest = json.loads((source / "view.json").read_bytes())
    view = manifest["view"]
    layers = view["layers"]
    if (
        json_digest(view) != manifest["view_sha256"]
        or view["schema_version"] != 1
        or view["kind"] != "runtime"
        or view["pdk_profile"] is not None
    ):
        raise ValueError("invalid runtime view")
    components = manifest["components"]
    if (
        not layers
        or len(layers) != len(components)
        or {layer["id"] for layer in layers} != components.keys()
    ):
        raise ValueError("component list mismatch")
    with staging(output) as root:
        for layer in layers:
            key = layer["id"]
            if not re.fullmatch(r"ecc-[a-z0-9_-]+", key) or layer["dest"] != ".":
                raise ValueError(f"invalid layer: {layer}")
            archive = source / f"{key}.tar.gz"
            meta = components[key]
            if (
                archive.is_symlink()
                or archive.stat().st_size > LIMIT
                or any(meta[k] != v for k, v in archive_meta(archive).items())
            ):
                raise ValueError(f"archive or chunk mismatch: {key}")
            if (
                unpack(archive, root) != layer["tree_sha256"]
                or meta["tree_sha256"] != layer["tree_sha256"]
            ):
                raise ValueError(f"tree mismatch: {key}")
        names = entries(root)
        for name in names:
            path = root / name
            if path.is_symlink() and not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"external symlink: {name}")
        if tree_digest(root, names) != manifest["tree_sha256"]:
            raise ValueError("reassembled onedir mismatch")
        print(f"verified {len(names)} entries, tree_sha256={manifest['tree_sha256']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="directory containing view.json and layer archives"
    )
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    reassemble(args.source, args.output)
