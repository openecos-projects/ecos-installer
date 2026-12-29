"""Shared ECOS v1 identities and reproducible tar writer for the packaging tools."""

import bz2
import gzip
import hashlib
import json
import os
import stat
import tarfile
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

CHUNK = 8 * 1024 * 1024
LIMIT = 450_000_000
MARKERS = {".ecos-complete.json", ".ecos-view.json"}


def write_json(path, obj):
    path.write_text(
        json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def json_digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def archive_meta(path):
    digest = hashlib.sha256()
    chunks = []
    with path.open("rb") as f:
        while data := f.read(CHUNK):
            digest.update(data)
            chunks.append(hashlib.sha256(data).hexdigest())
    return dict(
        archive_name=path.name,
        archive_sha256=digest.hexdigest(),
        size=path.stat().st_size,
        chunk_size=CHUNK,
        chunk_sha256s=chunks,
    )


@contextmanager
def staging(output):
    """Keep partial artifacts private and publish a new directory in one rename."""
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "payload"
        stage.mkdir()
        yield stage
        stage.rename(output)


def checked_path(name):
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or not p.parts or str(p) != name or "\n" in name:
        raise ValueError(f"unsafe path: {name!r}")
    return p


def check_link(path, target):
    if (
        os.path.isabs(target)
        or "\n" in target
        or ".." in Path(os.path.normpath(path.parent / target)).parts
    ):
        raise ValueError(f"unsafe link: {path} -> {target}")


def entries(root):
    return [str(p.relative_to(root)) for p in root.rglob("*") if p.name not in MARKERS]


class HashReader:
    """Hash the same bytes tar consumes, including when verifying release-files."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def tree_digest(root, names, *, tar=None, expected=None, readonly=False):
    paths = set()
    for name in names:
        path = checked_path(name)
        paths.add(path)
        paths.update(path.parents)
    paths.discard(Path("."))
    digest = hashlib.sha256()
    directories = set()
    for rel in sorted(paths, key=str):
        path = root / rel
        if rel.parent.parts and rel.parent not in directories:
            raise ValueError(f"non-directory parent: {path}")
        info = tarfile.TarInfo(str(rel))  # uid/gid/mtime = 0, no uname/gname
        mode = path.lstat().st_mode
        content = ""
        value = "0"
        if expected is not None and str(rel) in expected and not stat.S_ISREG(mode):
            raise ValueError(f"expected regular release file: {path}")
        if stat.S_ISDIR(mode):
            directories.add(rel)
            kind, info.type, info.mode = "D", tarfile.DIRTYPE, 0o555 if readonly else 0o755
        elif stat.S_ISLNK(mode) and expected is None:
            kind, info.type, info.mode = "L", tarfile.SYMTYPE, 0o777
            info.linkname = value = os.readlink(path)
            check_link(rel, value)
        elif stat.S_ISREG(mode):
            kind = "F"
            info.mode = 0o444 if readonly else (0o755 if mode & 0o111 else 0o644)
            with path.open("rb") as src:
                info.size = os.fstat(src.fileno()).st_size
                value = str(info.size)
                reader = HashReader(src)
                if tar is not None:
                    tar.addfile(info, reader)
                else:
                    while reader.read(CHUNK):
                        pass
                content = reader.digest.hexdigest()
                if src.read(1) or (expected is not None and expected[str(rel)] != content):
                    raise ValueError(f"SHA_MISMATCH: {rel}")
        else:
            raise ValueError(f"unsupported input: {path}")
        if tar is not None and kind != "F":
            tar.addfile(info)
        digest.update(f"{kind}\0{rel}\0{info.mode:04o}\0{value}\0{content}\n".encode())
    return digest.hexdigest()


def pack(root, names, archive, *, expected=None, readonly=False):
    with ExitStack() as stack:
        raw = stack.enter_context(archive.open("xb"))
        if archive.suffix == ".gz":
            raw = stack.enter_context(gzip.GzipFile("", "wb", 6, raw, mtime=0))
        elif archive.suffix == ".bz2":
            raw = stack.enter_context(bz2.BZ2File(raw, "wb"))
        elif archive.suffix != ".tar":
            raise ValueError(archive)
        tar = stack.enter_context(tarfile.open(fileobj=raw, mode="w"))
        tree = tree_digest(root, names, tar=tar, expected=expected, readonly=readonly)
    return dict(archive_meta(archive), tree_sha256=tree, strip_prefix="", read_only_data=readonly)
