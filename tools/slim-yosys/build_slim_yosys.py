"""Build a relocatable Yosys subset from a locked Linux OSS CAD Suite."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pdk-tiering"))
from ecos_archive import entries, pack, sha256, staging, write_json


@contextmanager
def suite_root(source):
    with tempfile.TemporaryDirectory() as tmp:
        base = source.resolve()
        if source.is_file():
            base = Path(tmp)
            with tarfile.open(source) as archive:
                archive.extractall(base, filter="data")
        if (base / "bin/yosys").is_file():
            yield base
        else:
            roots = [p.parent.parent for p in base.glob("*/bin/yosys")]
            if len(roots) != 1:
                raise ValueError("expected a single OSS CAD Suite root")
            yield roots[0].resolve()


def elf(path):
    with path.open("rb") as stream:
        return stream.read(4) == b"\x7fELF"


def dependencies(root, path):
    report = subprocess.check_output(
        ["readelf", "-Wld", path], text=True, env={**os.environ, "LC_ALL": "C"}
    )
    search = [root / "lib", root / "lib64"]
    for value in re.findall(r"\((?:RUNPATH|RPATH)\).*?\[(.*?)\]", report):
        for part in value.split(":"):
            expanded = part.replace("${ORIGIN}", str(path.parent)).replace(
                "$ORIGIN", str(path.parent)
            )
            directory = Path(expanded)
            if directory.is_absolute() and directory.resolve().is_relative_to(root):
                search.append(directory.resolve())
    needed = re.findall(r"\(NEEDED\).*?\[(.*?)\]", report)
    interp = re.search(r"Requesting program interpreter: (.*?)\]", report)
    if interp:
        needed.append(Path(interp[1]).name)
    for name in needed:
        if Path(name).name == name:
            for folder in search:
                candidate = folder / name
                if candidate.is_file() and candidate.resolve().is_relative_to(root):
                    yield candidate
                    break
            else:
                raise ValueError(f"{path}: missing suite dependency {name}")
        else:
            raise ValueError(f"{path}: unsupported dependency {name}")


def closure(root, seeds):
    pending = list(seeds)
    graph = {}
    selected = set()
    while pending:
        path = pending.pop()
        if path in selected:
            continue
        actual = path.resolve(strict=True)
        if not actual.is_relative_to(root) or not elf(actual):
            raise ValueError(f"invalid suite ELF: {path}")
        selected.add(path)
        if path.is_symlink():
            pending.append(Path(os.path.normpath(path.parent / os.readlink(path))))
            continue
        deps = sorted(set(dependencies(root, actual)))
        graph[str(path.relative_to(root))] = [str(p.relative_to(root)) for p in deps]
        pending.extend(deps)
    return selected, graph


def copy_payload(root, dest):
    seeds = []
    wrappers = {}
    for tool in ("yosys", "yosys-abc"):
        launcher = root / "bin" / tool
        if elf(launcher):
            seeds.append(launcher)
            continue
        script = launcher.read_text()
        target = re.search(r"/(libexec/[\w.-]+)", script)
        if not target:
            raise ValueError(f"unknown launcher: {launcher}")
        seeds.append(root / target[1])
        for loader in re.findall(r"/(lib(?:64)?/ld-[\w.-]+)", script):
            seeds.append(root / loader)
        # Upstream env bash, dirname and readlink require a host PATH. Keep
        # the pinned loader invocation and replace just the path prologue.
        if "release_bindir_abs=" in script:
            _, separator, body = script.partition('export PATH="$release_bindir_abs:$PATH"\n')
            if not separator or target[1] not in body:
                raise ValueError(f"unrecognized wrapper prologue: {launcher}")
            script = (
                """#!/bin/bash
set -e
release_bindir_abs="$(cd -P -- "${BASH_SOURCE[0]%/*}" && pwd)"
release_topdir_abs="$(cd -P -- "$release_bindir_abs/.." && pwd)"
export PATH="$release_bindir_abs${PATH:+:$PATH}"
"""
                + body
            )
        wrappers[tool] = script

    share = root / "share/yosys"
    tcl = root / "lib/tcl8.6"
    plugins = list((share / "plugins").glob("*.so"))
    if (
        not any(p.stem in ("slang", "read_slang") for p in plugins)
        or not (tcl / "init.tcl").is_file()
    ):
        raise ValueError("missing read_slang plugin or Tcl 8.6")
    seeds.extend(plugins)
    seeds.extend(tcl.rglob("*.so"))
    selected, graph = closure(root, seeds)
    for directory in (share, tcl, root / "license"):
        if directory.is_dir():
            shutil.copytree(directory, dest / directory.relative_to(root), symlinks=True)
    if (root / "VERSION").is_file():
        selected.add(root / "VERSION")
    for path in selected:
        target = dest / path.relative_to(root)
        target.parent.mkdir(exist_ok=True, parents=True)
        if not target.exists() and not target.is_symlink():
            shutil.copy2(path, target, follow_symlinks=False)
    for name, script in wrappers.items():
        target = dest / "bin" / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(script)
        target.chmod(0o755)
    # Under the bundled loader /proc/self/exe resolves inside lib/.
    if (root / "lib/yosys-abc").is_symlink():
        (dest / "lib/yosys-abc").symlink_to("../bin/yosys-abc")
    return graph


def logical_size(root):
    return sum(p.stat().st_size for p in root.rglob("*") if not p.is_symlink() and p.is_file())


def build(source, out, expected):
    digest = sha256(source) if source.is_file() else None
    if expected and expected != digest:
        raise ValueError("SHA_MISMATCH: input archive")
    with suite_root(source) as root, tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        graph = copy_payload(root, dest)
        meta = pack(dest, entries(dest), out / "slim-yosys.tar.gz")
        version = (dest / "VERSION").read_text().strip() if (dest / "VERSION").exists() else None
        launchers = {name: sha256(root / "bin" / name) for name in ("yosys", "yosys-abc")}
        write_json(
            out / "provenance.json",
            dict(
                source=source.name,
                source_archive_sha256=digest,
                upstream_launcher_sha256s=launchers,
                version=version,
                elf_dependencies=graph,
                component=meta,
            ),
        )
        sizes = dict(
            original_bytes=logical_size(root),
            slim_bytes=logical_size(dest),
            original_archive_bytes=source.stat().st_size if digest else None,
            slim_archive_bytes=meta["size"],
        )
        write_json(out / "sizes.json", sizes)
        print(sizes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="suite directory or tar archive")
    parser.add_argument("output", type=Path)
    parser.add_argument("--sha256", help="expected locked input archive digest")
    args = parser.parse_args()
    if args.source.is_dir() and args.output.resolve().is_relative_to(args.source.resolve()):
        parser.error("output must be outside the source tree")
    with staging(args.output) as out:
        build(args.source, out, args.sha256)
