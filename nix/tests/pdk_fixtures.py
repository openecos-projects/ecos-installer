# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0
"""Synthetic ICS55 9T PDK and release-asset fixtures for offline publication tests."""

import hashlib
import tarfile
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any

VTS = ("HVT", "LVT", "SVT")
CELL_LEFS = tuple(
    f"IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/lef/ICsprout55_9T{vt}_basic.lef" for vt in VTS
)
RCX_FILES = ("techfile/itf/ICsprout55_lefdef.map",) + tuple(
    f"techfile/{directory}/ICsprout55_{corner}.{ext}"
    for corner in ("TYP", "Cbest", "Cworst", "RCbest", "RCworst")
    for directory, ext in (("itf", "itf"), ("signoff", "captab"))
)
TECH_LEF = "prtech/techLEF/N551P6M_ecos.lef"
PLACEOPT_VERSION = "0.1.0"
PLACEOPT_ASSET = f"ecc-placeopt-v{PLACEOPT_VERSION}-linux-x86_64-cpu.tar.gz"
KEPLER_VERSION = "0.5.0-nightly.20260928"
KEPLER_ASSET = f"kepler-formal-{KEPLER_VERSION}-linux-x86_64.tar.gz"
LIBERTY_SPECS = tuple(
    (
        f"ICsprout55_SC9T_BASIC_{vt}_liberty_nldm.tar.bz2",
        f"IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}",
        f"ICsprout55_9T{vt}_tt_v1p2_25c_basic_nldm.lib",
    )
    for vt in VTS
)
GDS_SPECS = tuple(
    (
        f"ICsprout55_SC9T_BASIC_{vt}_gds.tar.bz2",
        f"IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}",
        f"ICsprout55_9T{vt}_basic.gds",
    )
    for vt in VTS
) + (("ICsprout_55LLULP1225_IO_0901_gds.tar.bz2", "IP/IO", "IC055L_GPIO3P3V_CDG_6M_0901.gds"),)
NIGHTLY_COMMIT = "0123456789abcdef0123456789abcdef01234567"
BASE_ASSET = f"icsprout55-pdk-{NIGHTLY_COMMIT}.tar.gz"


@dataclass
class PackedAsset:
    name: str
    data: bytes
    sha256: str
    dest: str | None = None
    kind: str = "archive"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pack_tar(members: dict[str, bytes | None], *, compression: str) -> bytes:
    buffer = BytesIO()
    mode = {"gz": "w:gz", "bz2": "w:bz2"}[compression]
    with tarfile.open(fileobj=buffer, mode=mode) as tar:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
                continue
            info.size = len(content)
            base = PurePosixPath(name).name
            info.mode = (
                0o755
                if content.startswith(b"#!")
                or base in {"ecc", "yosys", "ecc-placeopt", "kepler-formal"}
                else 0o644
            )
            tar.addfile(info, BytesIO(content))
    return buffer.getvalue()


def build_pdk_base_archive(assets: dict[str, PackedAsset]) -> bytes:
    members: dict[str, bytes | None] = {TECH_LEF: b"VERSION 5.8 ;\n"}
    members["VERSION"] = b"ics55-v2\n"
    for path in RCX_FILES:
        members[path] = b"test process data"
    members["release-assets.sha256"] = "".join(
        f"{entry.sha256}  {entry.name}\n" for entry in assets.values() if entry.dest
    ).encode()
    for path in CELL_LEFS:
        members[path] = b"MACRO TEST ;\nEND TEST\n"
    files = []
    for entry in assets.values():
        if not entry.dest:
            continue
        with tarfile.open(fileobj=BytesIO(entry.data)) as tar:
            for member in tar:
                data = tar.extractfile(member).read()
                files.append(f"{sha256_bytes(data)}  {entry.dest}/{member.name}\n")
    members["release-files.sha256"] = "".join(sorted(files)).encode()
    return pack_tar(
        {f"icsprout55-pdk-{NIGHTLY_COMMIT}/{k}": v for k, v in members.items()}, compression="gz"
    )


@lru_cache
def legacy_cnb_base(data: bytes) -> bytes:
    with tarfile.open(fileobj=BytesIO(data)) as archive:
        return pack_tar(
            {
                member.name.split("/", 1)[1]: archive.extractfile(member).read()
                for member in archive
                if member.isfile()
            },
            compression="gz",
        )


def build_named_bz2(kind: str, filename: str) -> bytes:
    member = f"{kind}/{filename}"
    members = {member: b"contents of %s\n" % member.encode()}
    if kind == "liberty":
        for group, temps in (
            ("ff_v1p1", (-40, 125, 85)),
            ("ff_v1p32", (-40, 125, 85)),
            ("ss_v0p9", (-40, 125, 85)),
            ("ss_v1p08", (-40, 125, 85)),
            ("tt_v1p0", (25, 85)),
            ("tt_v1p2", (25, 85)),
        ):
            for temp in temps:
                path = member.replace("tt_v1p2_25c", f"{group}_{temp}c")
                members[path] = f"library (test) {{ /* {path} */ }}\n".encode()
    if filename.startswith("IC055L"):
        members["gds/IC055L_PAD_1P6M_5IM_T4M2.gds"] = b"pad"
    return pack_tar(members, compression="bz2")


def build_release_assets() -> dict[str, PackedAsset]:
    assets: dict[str, PackedAsset] = {}
    ecc = pack_tar({"ecc": b"#!/bin/sh\necho ecc\n"}, compression="gz")
    assets["ecc-cli-linux-x86_64.tar.gz"] = PackedAsset(
        "ecc-cli-linux-x86_64.tar.gz", ecc, sha256_bytes(ecc)
    )
    oss = pack_tar({"oss-cad-suite/bin/yosys": b"#!/bin/sh\necho yosys\n"}, compression="gz")
    assets["oss-cad-suite-linux-x64-20260827.tgz"] = PackedAsset(
        "oss-cad-suite-linux-x64-20260827.tgz", oss, sha256_bytes(oss)
    )
    placeopt = pack_tar(
        {
            f"ecc-placeopt-v{PLACEOPT_VERSION}-linux-x86_64-cpu/bin/ecc-placeopt": b"#!/bin/sh\necho ecc-placeopt\n"
        },
        compression="gz",
    )
    assets[PLACEOPT_ASSET] = PackedAsset(PLACEOPT_ASSET, placeopt, sha256_bytes(placeopt))
    kepler = pack_tar(
        {f"kepler-formal-{KEPLER_VERSION}-linux-x86_64/bin/kepler-formal": b"#!/bin/sh\nexit 0\n"},
        compression="gz",
    )
    assets[KEPLER_ASSET] = PackedAsset(KEPLER_ASSET, kepler, sha256_bytes(kepler))
    for name, dest, filename in LIBERTY_SPECS:
        data = build_named_bz2("liberty", filename)
        assets[name] = PackedAsset(name, data, sha256_bytes(data), dest=dest, kind="liberty")
    for name, dest, filename in GDS_SPECS:
        data = build_named_bz2("gds", filename)
        assets[name] = PackedAsset(name, data, sha256_bytes(data), dest=dest, kind="gds")
    pdk_base = build_pdk_base_archive(assets)
    assets[BASE_ASSET] = PackedAsset(BASE_ASSET, pdk_base, sha256_bytes(pdk_base))
    return assets


def liberty_paths() -> tuple[str, ...]:
    return tuple(f"{dest}/liberty/{filename}" for _, dest, filename in LIBERTY_SPECS)


def default_routes(assets: dict[str, PackedAsset]) -> dict[str, dict[str, Any]]:
    routes: dict[str, dict[str, Any]] = {}
    for asset in assets.values():
        payload = {"data": asset.data}
        routes[f"/github/{asset.name}"] = payload
        routes[f"/cnb/{asset.name}"] = (
            {"data": legacy_cnb_base(asset.data)} if asset.name == BASE_ASSET else payload
        )
    return routes
