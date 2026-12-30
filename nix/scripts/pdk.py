"""Freeze the exact 9T base and build mutually exclusive Snapshot layers from locked archives."""

import bz2
import concurrent.futures
import gzip
import hashlib
import os
import re
import tarfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from envelope import load
from objects import fetch, relative

PROFILES = load(Path(__file__).parents[1] / "modules/core/profiles.json")
BASE = "pdk_pkg:icsprout55-base"
PREFIX = "pdk_pkg:ics55-9t-"
CORE = {"ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c"}
STA = {"ss_v1p08_-40c", "ff_v1p32_125c"}


def checksums(data):
    result = {}
    for line in data.decode().splitlines():
        sha, path = line.split(maxsplit=1)
        if not re.fullmatch("[0-9a-f]{64}", sha) or path in result:
            raise ValueError("invalid upstream checksum list")
        result[path] = sha
    return result


def base_files(path, prefix):
    with tarfile.open(path) as tar:
        if tar.extractfile(f"{prefix}/VERSION").read().strip() != b"ics55-v2":
            raise ValueError("expected ICS55 9T")
        pattern = re.compile(rf"{re.escape(prefix)}/((?:sha256/)?release-[^/]*\.sha256)")
        manifests = {}
        for member in tar:
            match = pattern.fullmatch(member.name)
            if not match:
                continue
            name = match[1]
            if not member.isfile() or name in manifests:
                raise ValueError(f"invalid or duplicate PDK manifest: {name}")
            manifests[name] = member
        split = any(name.startswith("sha256/") for name in manifests)
        if split and any("/" not in name for name in manifests):
            raise ValueError("ambiguous PDK manifests")

        def read(kind):
            name = ("sha256/" if split else "") + f"release-{kind}.sha256"
            if name not in manifests:
                raise ValueError(f"missing PDK manifest: {name}")
            return checksums(tar.extractfile(manifests[name]).read())

        def merged(kind, ccs_kind):
            sums = read(kind)
            if split:
                ccs = read(ccs_kind)
                if overlap := sums.keys() & ccs.keys():
                    raise ValueError(f"duplicate PDK checksum: {min(overlap)}")
                sums.update(ccs)
            return sums

        return merged("assets", "ccs-lib-archives"), merged("files", "ccs-lib-files")


def layer(path):
    if path.endswith(".gds"):
        return "gds"
    match = re.search(r"/ICsprout55_9T(HVT|LVT|SVT)_((ss|tt|ff)_.+)_basic_(nldm|ccs)\.lib$", path)
    if not match:
        raise ValueError(f"unexpected 9T file {path}")
    vt, corner, speed, model = match.groups()
    if model == "ccs":
        return f"ccs-{vt.lower()}-{speed}"
    return "nldm-" + ("core" if corner in CORE else "sta" if corner in STA else "extra")


@contextmanager
def pack(path):
    if path.suffix == ".bz2":
        with (
            bz2.BZ2File(path, "wb", compresslevel=1) as compressed,
            tarfile.open(fileobj=compressed, mode="w|") as tar,
        ):
            yield tar
        return
    with (
        path.open("wb") as out,
        gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0, compresslevel=3) as gz,
        tarfile.open(fileobj=gz, mode="w|") as tar,
    ):
        yield tar


class VerifiedReader:
    def __init__(self, file):
        self.file = file
        self.sha = hashlib.sha256()

    def read(self, n):
        block = self.file.read(n)
        self.sha.update(block)
        return block


def split_package(src, dest, expected, seen, outputs):
    with tarfile.open(src, "r|*") as tar:
        for member in tar:
            if member.isdir():
                continue
            path = relative(dest + "/" + member.name, "")
            if not member.isfile() or path not in expected or path in seen:
                raise ValueError(f"unexpected PDK member {path}")
            reader = VerifiedReader(tar.extractfile(member))
            info = tarfile.TarInfo(path)
            info.size = member.size
            target = layer(path)
            if target not in outputs:
                raise ValueError(f"unexpected PDK layer {target} for {path}")
            outputs[target].addfile(info, reader)
            if reader.sha.hexdigest() != expected[path]:
                raise ValueError(f"PDK file SHA mismatch: {path}")
            seen.add(path)


def build(registry, work, emit):
    version = registry["pdks"][0]["versions"][0]
    commit = version["version"]
    base = version["platforms"]["all-platform"]
    path = work / f"icsprout55-pdk-{commit}.tar.gz"
    fetch(base["url"], {"archive_sha256": base["sha256"], "size": base["size"]}, path)
    assets, files = base_files(path, base["strip_prefix"])
    emit(BASE, path, base["strip_prefix"], commit, commit)
    packages = base["packages"]
    # The seven legacy packages share a release directory with the nine CCS archives.
    legacy_inputs = {p["path"]: p for p in packages}
    if len(legacy_inputs) != 7:
        raise ValueError("incomplete 9T archive set")
    release = packages[0]["url"].rsplit("/", 1)[0]
    inputs = legacy_inputs.copy()
    ccs_inputs = {}
    for cid in PROFILES["pdk_profiles"]["ics55-9t-ccs"]:
        vt, speed = cid.split("-")[-2:]
        stem = f"ICsprout55_SC9T_BASIC_{vt.upper()}"
        name = f"{stem}_liberty_ccs_{speed}.tar.bz2"
        ccs_inputs[f"ccs-{vt}-{speed}"] = name
        inputs[name] = {
            "url": f"{release}/{name}",
            "sha256": assets[name],
            "dest": "IP/STD_cell/" + stem,
        }
    if len(inputs) != 16:
        raise ValueError("incomplete 9T archive set")
    for name, pkg in sorted(inputs.items()):
        if assets[name] != pkg["sha256"]:
            raise ValueError(f"wrong PDK package lock {name}")
    wanted = {p for p in files if p.endswith((".gds", ".lib"))}
    names = {layer(p) for p in wanted}
    legacy_layers = {"gds": 5, "nldm-core": 9, "nldm-sta": 6, "nldm-extra": 33}
    for name, n in legacy_layers.items():
        if sum(layer(p) == name for p in wanted) != n:
            raise ValueError(f"wrong {name} coverage")
    if names != legacy_layers.keys() | ccs_inputs.keys():
        raise ValueError("incomplete PDK release-files coverage")
    # The 33 extra corners exceed 450 MB at gzip level 3. Keep the
    # upstream compression for the larger, opt-in data layers.
    paths = {}
    for name in names:
        suffix = "bz2" if name == "nldm-extra" or name.startswith("ccs-") else "gz"
        paths[name] = work / f"ics55-9t-{name}.tar.{suffix}"

    def pack_task(task):
        task_seen = set()
        source = work / f"input-{task}.tar.bz2"
        if task == "legacy":
            layers = legacy_layers
            batch = sorted(legacy_inputs.items())
        else:
            layers = [task]
            name = ccs_inputs[task]
            batch = [(name, inputs[name])]
        with ExitStack() as stack:
            outputs = {name: stack.enter_context(pack(paths[name])) for name in layers}
            for name, pkg in batch:
                lock = {"archive_sha256": assets[name]}
                if "size" in pkg:
                    lock["size"] = pkg["size"]
                try:
                    fetch(pkg["url"], lock, source)
                    split_package(source, pkg["dest"], files, task_seen, outputs)
                finally:
                    source.unlink(missing_ok=True)
        return task_seen

    # Start the six largest CCS archives first, then legacy and the smaller tt archives.
    tasks = sorted(name for name in ccs_inputs if name.endswith(("-ss", "-ff")))
    tasks.append("legacy")
    tasks.extend(sorted(name for name in ccs_inputs if name.endswith("-tt")))
    seen = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        futures = [pool.submit(pack_task, task) for task in tasks]
        try:
            for future in concurrent.futures.as_completed(futures):
                task_seen = future.result()
                if overlap := seen & task_seen:
                    raise ValueError(f"duplicate PDK member {min(overlap)}")
                seen.update(task_seen)
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    if seen != wanted:
        raise ValueError("incomplete PDK release-files coverage")
    for name, path in sorted(paths.items()):
        emit(PREFIX + name, path, "", commit, commit)
