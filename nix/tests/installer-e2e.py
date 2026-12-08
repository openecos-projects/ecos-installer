#!/usr/bin/env python3
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0
"""Installer behaviour checks. Stdlib only; does not import ecos_release."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

CELL_LEFS = (
    "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CR/lef/ics55_LLSC_H7CR_ecos.lef",
    "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CL/lef/ics55_LLSC_H7CL_ecos.lef",
)
TECH_LEF = "prtech/techLEF/N551P6M_ecos.lef"
SIZER_VERSION = "0.1.0-alpha"
SIZER_ASSET = f"ecc-sizer-{SIZER_VERSION}-linux-x64.tar.gz"
KEPLER_VERSION = "0.5.0-nightly.20260928"
KEPLER_ASSET = f"kepler-formal-{KEPLER_VERSION}-linux-x86_64.tar.gz"
LIBERTY_SPECS = (
    (
        "ics55_LLSC_H7CH_liberty.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CH",
        "h7ch.lib",
    ),
    (
        "ics55_LLSC_H7CL_liberty.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CL",
        "h7cl.lib",
    ),
    (
        "ics55_LLSC_H7CR_liberty.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CR",
        "h7cr.lib",
    ),
)
GDS_SPECS = (
    (
        "ics55_LLSC_H7CH_gds.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CH",
        "h7ch.gds",
    ),
    (
        "ics55_LLSC_H7CL_gds.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CL",
        "h7cl.gds",
    ),
    (
        "ics55_LLSC_H7CR_gds.tar.bz2",
        "IP/STD_cell/ics55_LLSC_H7C_V1p10C100/ics55_LLSC_H7CR",
        "h7cr.gds",
    ),
    (
        "ICsprout_55LLULP1233_IO_251013_gds.tar.bz2",
        "IP/IO/ICsprout_55LLULP1233_IO_251013",
        "io.gds",
    ),
)
PLACEHOLDERS = (
    "ECC_VERSION",
    "ECC_TAG",
    "ECC_ASSET_NAME",
    "ECC_SHA256",
    "ECC_SIZE",
    "ECC_GITHUB_URL",
    "ECC_CNB_URL",
    "MIN_GLIBC_MAJOR",
    "MIN_GLIBC_MINOR",
    "OSS_CAD_VERSION",
    "OSS_CAD_ASSET_NAME",
    "OSS_CAD_SHA256",
    "OSS_CAD_URL",
    "OSS_CAD_CNB_URL",
    "SIZER_VERSION",
    "SIZER_ASSET_NAME",
    "SIZER_SHA256",
    "SIZER_URL",
    "SIZER_CNB_URL",
    "SIZER_CNB_SHA256",
    "KEPLER_VERSION",
    "KEPLER_ASSET_NAME",
    "KEPLER_SHA256",
    "KEPLER_URL",
    "KEPLER_CNB_URL",
    "PDK_NAME",
    "PDK_VERSION",
    "PDK_BASE_ASSET_NAME",
    "PDK_BASE_SHA256",
    "PDK_BASE_URL",
    "PDK_BASE_CNB_URL",
    "PDK_BASE_CNB_SHA256",
    "PDK_TECH_LEF",
    "PDK_CELL_LEFS",
    "PDK_ASSET_TABLE",
    "PDK_LIBERTY_FILES",
    "NIGHTLY_API_URL",
    "NIGHTLY_GITHUB_URL",
    "NIGHTLY_CNB_URL",
    "NIGHTLY_BUNDLE_NAME",
    "NIGHTLY_TAG_RE",
    "BACKEND_SETTINGS",
)

NIGHTLY_BUNDLE = "ecc-cli-nightly-linux-x86_64"
# Mirrors NIGHTLY_TAG_BODY_RE in nightly/lib/common.sh.
NIGHTLY_TAG_RE = r"v[0-9]+\.[0-9]+\.[0-9]+-nightly\.[0-9]{8}(\.[1-9][0-9]*)?"
NIGHTLY_COMMIT = "0123456789abcdef0123456789abcdef01234567"
NIGHTLY_ECC_VERSION = "0.1.0-alpha.12-nightly.20261013.g0123456"
NIGHTLY_SIZER_VERSION = "0.1.0-nightly.20261013.g0123456"
NIGHTLY_KEPLER_VERSION = "0.5.0-nightly.20261013"
NIGHTLY_PDK_VERSION = "v1.10.103"
NIGHTLY_STUDIO_VERSION = "1.0.0-nightly.20261013.g0123456"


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
                or base in {"ecc", "yosys", "torch_shm_manager", "Sizer", "kepler-formal"}
                else 0o644
            )
            tar.addfile(info, BytesIO(content))
    return buffer.getvalue()


def ecc_script(version: str, *, fail: bool = False) -> bytes:
    status = "1" if fail else "0"
    return f"""#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "ecc {version}"
  exit {status}
fi
if [ "$1" = "version" ] && [ "${{2:-}}" = "--json" ]; then
  echo '{{"schema_version":1,"runtime":"ECC CLI","ecc":"{version}"}}'
  exit {status}
fi
if [ "$1" = "--install-completion" ]; then
  if [ -n "${{ECC_TEST_COMPLETION_LOG:-}}" ]; then
    printf 'shell=%s\\n' "${{SHELL:-}}" >> "$ECC_TEST_COMPLETION_LOG"
    printf 'parent=%s\\n' "$(cat "/proc/$PPID/comm" 2>/dev/null || printf unknown)" >> "$ECC_TEST_COMPLETION_LOG"
  fi
  exit "${{ECC_TEST_COMPLETION_EXIT:-0}}"
fi
if [ "$1" = "dump-env" ]; then
  printf 'OSS=%s\\n' "${{CHIPCOMPILER_OSS_CAD_DIR-}}"
  printf 'ECC_PDK_ROOT=%s\\n' "${{ECC_PDK_ROOT-}}"
  printf 'CHIPCOMPILER_ICS55_PDK_ROOT=%s\\n' "${{CHIPCOMPILER_ICS55_PDK_ROOT-}}"
  printf 'SIZER_ROOT=%s\\n' "${{CHIPCOMPILER_ECC_SIZER_ROOT-}}"
  printf 'KEPLER_ROOT=%s\\n' "${{CHIPCOMPILER_KEPLER_FORMAL_ROOT-}}"
  printf 'PATH=%s\\n' "$PATH"
  printf 'YOSYS_PLUGINPATH=%s\\n' "${{YOSYS_PLUGINPATH-}}"
  printf 'YOSYS_DATDIR=%s\\n' "${{YOSYS_DATDIR-}}"
  exit 0
fi
exit {status}
""".encode()


def yosys_script(*, slang: bool = True) -> bytes:
    if slang:
        body = """
case "$cmd" in
  "help read_slang") echo "read_slang -- read SystemVerilog"; exit 0 ;;
  "plugin -i slang") exit 0 ;;
esac
exit 1
"""
    else:
        body = """
case "$cmd" in
  "help read_slang") echo "No such command: read_slang"; exit 0 ;;
  "plugin -i slang") exit 1 ;;
esac
exit 1
"""
    return f"""#!/bin/sh
cmd=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --version) echo "Yosys 0.67 (test)"; exit 0 ;;
    -Q|-T) ;;
    -p) cmd="$2"; shift ;;
  esac
  shift
done
{body}
""".encode()


@dataclass
class PackedAsset:
    name: str
    data: bytes
    sha256: str
    dest: str | None = None
    kind: str = "archive"


def build_ecc_archive(version: str = "0.1.0-alpha.11", *, fail: bool = False) -> bytes:
    return pack_tar(
        {"ecc": ecc_script(version, fail=fail), "_internal/torch/bin/torch_shm_manager": b"shm\n"},
        compression="gz",
    )


def build_oss_archive(*, slang: bool = True) -> bytes:
    return pack_tar(
        {
            "oss-cad-suite/bin/yosys": yosys_script(slang=slang),
            "oss-cad-suite/share/yosys/plugins/.keep": b"",
        },
        compression="gz",
    )


def sizer_script(version: str = SIZER_VERSION) -> bytes:
    return f"""#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "OpenROAD v{version}"
  echo "Usage : sizer -env <env_file> -f <cmd_file>"
  exit 1
fi
exit 0
""".encode()


def build_sizer_archive(*, version: str = SIZER_VERSION) -> bytes:
    return pack_tar(
        {
            f"ecc-sizer-{version}/bin/Sizer": sizer_script(version),
            f"ecc-sizer-{version}/libexec/Sizer": b"ELF-sizer-payload\n",
            f"ecc-sizer-{version}/lib/ld-linux-x86-64.so.2": b"ELF-loader\n",
            f"ecc-sizer-{version}/src/sizer_os.tcl": b"# sizer os sentinel\n",
        },
        compression="gz",
    )


def build_sizer_symlink_archive() -> bytes:
    # bin/Sizer symlinks to an executable that emits the correct banner, so
    # only the symlink rejection (not the version smoke test) can fail it.
    top = f"ecc-sizer-{SIZER_VERSION}"
    script = sizer_script()
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name in (f"{top}/bin", f"{top}/lib", f"{top}/libexec", f"{top}/src"):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        info = tarfile.TarInfo(f"{top}/libexec/Sizer")
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, BytesIO(script))
        loader = b"ELF-loader\n"
        info = tarfile.TarInfo(f"{top}/lib/ld-linux-x86-64.so.2")
        info.size = len(loader)
        info.mode = 0o644
        tar.addfile(info, BytesIO(loader))
        sentinel = b"# sizer os sentinel\n"
        info = tarfile.TarInfo(f"{top}/src/sizer_os.tcl")
        info.size = len(sentinel)
        info.mode = 0o644
        tar.addfile(info, BytesIO(sentinel))
        link = tarfile.TarInfo(f"{top}/bin/Sizer")
        link.type = tarfile.SYMTYPE
        link.linkname = "../libexec/Sizer"
        link.mode = 0o755
        tar.addfile(link)
    return buffer.getvalue()


def build_sizer_root_symlink_archive() -> bytes:
    # The top-level ecc-sizer-<version> entry is a symlink to payload/, so a
    # root found by following it validates but promote_dir would move only
    # the link and leave a dangling destination behind.
    top = f"ecc-sizer-{SIZER_VERSION}"
    script = sizer_script()
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name in ("payload/bin", "payload/lib", "payload/libexec", "payload/src"):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        info = tarfile.TarInfo("payload/bin/Sizer")
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, BytesIO(script))
        payload = b"ELF-sizer-payload\n"
        info = tarfile.TarInfo("payload/libexec/Sizer")
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, BytesIO(payload))
        loader = b"ELF-loader\n"
        info = tarfile.TarInfo("payload/lib/ld-linux-x86-64.so.2")
        info.size = len(loader)
        info.mode = 0o644
        tar.addfile(info, BytesIO(loader))
        sentinel = b"# sizer os sentinel\n"
        info = tarfile.TarInfo("payload/src/sizer_os.tcl")
        info.size = len(sentinel)
        info.mode = 0o644
        tar.addfile(info, BytesIO(sentinel))
        root = tarfile.TarInfo(top)
        root.type = tarfile.SYMTYPE
        root.linkname = "payload"
        root.mode = 0o755
        tar.addfile(root)
    return buffer.getvalue()


def build_kepler_archive(*, version: str = KEPLER_VERSION) -> bytes:
    top = f"kepler-formal-{version}-linux-x86_64"
    wrapper = f"""#!/bin/sh
# Mirrors the real top-level wrapper: sets LD_LIBRARY_PATH to lib/ and execs
# bin/kepler-formal.
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname "$0")" && pwd)"
export LD_LIBRARY_PATH="${{SCRIPT_DIR}}/lib${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}"
exec "${{SCRIPT_DIR}}/bin/kepler-formal" "$@"
""".encode()
    binary = f"""#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "kepler-formal {version}"
  exit 0
fi
exit 0
""".encode()
    return pack_tar(
        {
            f"{top}/kepler-formal": wrapper,
            f"{top}/bin/kepler-formal": binary,
            f"{top}/lib/libnaja_runtime.so": b"ELF-kepler-payload\n",
        },
        compression="gz",
    )


def build_pdk_base_archive() -> bytes:
    members: dict[str, bytes | None] = {f"icsprout55-pdk/{TECH_LEF}": b"VERSION 5.8 ;\n"}
    for path in CELL_LEFS:
        members[f"icsprout55-pdk/{path}"] = b"MACRO TEST ;\nEND TEST\n"
    return pack_tar(members, compression="gz")


def build_named_bz2(kind: str, filename: str) -> bytes:
    # Real supplemental archives carry a top-level liberty/ or gds/ directory,
    # so the installer extracts them beside the cell or IO parent directory.
    member = f"{kind}/{filename}"
    return pack_tar({member: b"contents of %s\n" % member.encode()}, compression="bz2")


def build_release_assets(*, version: str = "0.1.0-alpha.11") -> dict[str, PackedAsset]:
    assets: dict[str, PackedAsset] = {}
    ecc = build_ecc_archive(version)
    assets["ecc-cli-linux-x86_64.tar.gz"] = PackedAsset(
        "ecc-cli-linux-x86_64.tar.gz", ecc, sha256_bytes(ecc)
    )
    oss = build_oss_archive()
    assets["oss-cad-suite-linux-x64-20260827.tgz"] = PackedAsset(
        "oss-cad-suite-linux-x64-20260827.tgz", oss, sha256_bytes(oss)
    )
    sizer = build_sizer_archive()
    assets[SIZER_ASSET] = PackedAsset(SIZER_ASSET, sizer, sha256_bytes(sizer))
    kepler = build_kepler_archive()
    assets[KEPLER_ASSET] = PackedAsset(KEPLER_ASSET, kepler, sha256_bytes(kepler))
    pdk_base = build_pdk_base_archive()
    assets["icsprout55-pdk-v1.10.102.tar.gz"] = PackedAsset(
        "icsprout55-pdk-v1.10.102.tar.gz", pdk_base, sha256_bytes(pdk_base)
    )
    for name, dest, filename in LIBERTY_SPECS:
        data = build_named_bz2("liberty", filename)
        assets[name] = PackedAsset(name, data, sha256_bytes(data), dest=dest, kind="liberty")
    for name, dest, filename in GDS_SPECS:
        data = build_named_bz2("gds", filename)
        assets[name] = PackedAsset(name, data, sha256_bytes(data), dest=dest, kind="gds")
    return assets


def liberty_paths() -> tuple[str, ...]:
    return tuple(f"{dest}/liberty/{filename}" for _, dest, filename in LIBERTY_SPECS)


def nightly_manifest(
    tag: str,
    *,
    cell_lefs: tuple[str, ...] = CELL_LEFS,
    liberty: tuple[str, ...] = (),
    tech_lef: str = TECH_LEF,
) -> bytes:
    # Strict-subset TOML, same shape as nix/modules/nightly.nix renders.
    libs = liberty or liberty_paths()
    quoted = ", ".join(f'"{p}"' for p in cell_lefs)
    quoted_libs = ", ".join(f'"{p}"' for p in libs)
    return f"""# test fixture
tag = "{tag}"
[tools.ecc]
version = "{NIGHTLY_ECC_VERSION}"
commit = "{NIGHTLY_COMMIT}"

[tools.ecc-sizer]
version = "{NIGHTLY_SIZER_VERSION}"
commit = "{NIGHTLY_COMMIT}"

[tools.kepler-formal]
version = "{NIGHTLY_KEPLER_VERSION}"
commit = "{NIGHTLY_COMMIT}"

[tools.ecos-studio]
version = "{NIGHTLY_STUDIO_VERSION}"
commit = "{NIGHTLY_COMMIT}"

[tools.pdk]
version = "{NIGHTLY_PDK_VERSION}"
commit = "{NIGHTLY_COMMIT}"

[pdk]
tech_lef = "{tech_lef}"
cell_lefs = [ {quoted} ]
liberty_files = [ {quoted_libs} ]
""".encode()


def build_nightly_bundle(
    tag: str,
    *,
    manifest: bytes | None = None,
    drop_pdk_files: bool = False,
    extra_members: dict[str, bytes] | None = None,
) -> bytes:
    # The assembled bundle layout: ecc/ onedir, ecc-sizer/ and kepler-formal/
    # portable runtimes, pdk/ fully assembled (no supplementals), studio/.
    members: dict[str, bytes | None] = {
        f"{NIGHTLY_BUNDLE}/ecc/ecc": ecc_script(NIGHTLY_ECC_VERSION),
        f"{NIGHTLY_BUNDLE}/ecc/_internal/torch/bin/torch_shm_manager": b"shm\n",
        f"{NIGHTLY_BUNDLE}/ecc-sizer/bin/Sizer": sizer_script(NIGHTLY_SIZER_VERSION),
        f"{NIGHTLY_BUNDLE}/ecc-sizer/libexec/Sizer": b"ELF-sizer-payload\n",
        f"{NIGHTLY_BUNDLE}/ecc-sizer/lib/ld-linux-x86-64.so.2": b"ELF-loader\n",
        f"{NIGHTLY_BUNDLE}/ecc-sizer/src/sizer_os.tcl": b"# sizer os sentinel\n",
        f"{NIGHTLY_BUNDLE}/kepler-formal/kepler-formal": b"#!/bin/sh\nexit 0\n",
        f"{NIGHTLY_BUNDLE}/kepler-formal/bin/kepler-formal": b"#!/bin/sh\nexit 0\n",
        f"{NIGHTLY_BUNDLE}/kepler-formal/lib/libnaja_runtime.so": b"ELF-kepler-payload\n",
        f"{NIGHTLY_BUNDLE}/studio/ECOS-Studio_test_x86_64.AppImage": b"appimage\n",
    }
    if not drop_pdk_files:
        members[f"{NIGHTLY_BUNDLE}/pdk/{TECH_LEF}"] = b"VERSION 5.8 ;\n"
        for path in CELL_LEFS:
            members[f"{NIGHTLY_BUNDLE}/pdk/{path}"] = b"MACRO TEST ;\nEND TEST\n"
        for path in liberty_paths():
            members[f"{NIGHTLY_BUNDLE}/pdk/{path}"] = b"library (t) {}\n"
    for name, content in (extra_members or {}).items():
        members[f"{NIGHTLY_BUNDLE}/{name}"] = content
    if manifest is not None:
        members[f"{NIGHTLY_BUNDLE}/ecos-manifest.toml"] = manifest
    return pack_tar(members, compression="gz")


def sidecar(data: bytes) -> bytes:
    return f"{sha256_bytes(data)}  {NIGHTLY_BUNDLE}.tar.gz\n".encode()


def releases_json(tags: list[str]) -> bytes:
    entries = ", ".join(f'{{"tag_name": "{t}", "prerelease": true}}' for t in tags)
    return f"[{entries}]".encode()


class AssetServer(ThreadingHTTPServer):
    def __init__(self, routes: dict[str, dict[str, Any]]) -> None:
        super().__init__(("127.0.0.1", 0), _AssetHandler)
        self.routes = routes
        self.requests: list[str] = []


class _AssetHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self.server.requests.append(self.path)  # type: ignore[attr-defined]
        route = self.server.routes.get(self.path)  # type: ignore[attr-defined]
        if route is None:
            self.send_error(404)
            return
        if "redirect" in route:
            self.send_response(302)
            self.send_header("Location", route["redirect"])
            self.end_headers()
            return
        status = int(route.get("status", 200))
        if status != 200:
            self.send_error(status)
            return
        data: bytes = route.get("data", b"")
        stall = float(route.get("stall", 0))
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if stall:
            self.wfile.write(data[:64] if data else b"x")
            self.wfile.flush()
            time.sleep(stall)
            return
        self.wfile.write(data)


def start_server(routes: dict[str, dict[str, Any]]) -> AssetServer:
    server = AssetServer(routes)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def server_base(server: AssetServer) -> str:
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


def default_routes(assets: dict[str, PackedAsset]) -> dict[str, dict[str, Any]]:
    routes: dict[str, dict[str, Any]] = {}
    for asset in assets.values():
        payload = {"data": asset.data}
        routes[f"/github/{asset.name}"] = payload
        routes[f"/cnb/{asset.name}"] = payload
    return routes


def render_installer(
    template: str,
    assets: dict[str, PackedAsset],
    base: str,
    *,
    version: str = "0.1.0-alpha.11",
    ecc_github: str | None = None,
    ecc_cnb: str | None = None,
    backend: dict[str, str] | None = None,
) -> str:
    ecc = assets["ecc-cli-linux-x86_64.tar.gz"]
    oss = assets["oss-cad-suite-linux-x64-20260827.tgz"]
    sizer = assets[SIZER_ASSET]
    kepler = assets[KEPLER_ASSET]
    pdk_base = assets["icsprout55-pdk-v1.10.102.tar.gz"]
    rows = []
    for spec in (*LIBERTY_SPECS, *GDS_SPECS):
        packed = assets[spec[0]]
        rows.append(
            "\t".join(
                (
                    packed.name,
                    packed.sha256,
                    f"{base}/github/{packed.name}",
                    f"{base}/cnb/{packed.name}",
                    packed.dest or "",
                )
            )
        )
    mapping = {
        "ECC_VERSION": version,
        "ECC_TAG": f"v{version}",
        "ECC_ASSET_NAME": ecc.name,
        "ECC_SHA256": ecc.sha256,
        "ECC_SIZE": str(len(ecc.data)),
        "ECC_GITHUB_URL": ecc_github or f"{base}/github/{ecc.name}",
        "ECC_CNB_URL": ecc_cnb or f"{base}/cnb/{ecc.name}",
        "MIN_GLIBC_MAJOR": "2",
        "MIN_GLIBC_MINOR": "34",
        "OSS_CAD_VERSION": "20260827",
        "OSS_CAD_ASSET_NAME": oss.name,
        "OSS_CAD_SHA256": oss.sha256,
        "OSS_CAD_URL": f"{base}/github/{oss.name}",
        "OSS_CAD_CNB_URL": f"{base}/cnb/{oss.name}",
        "SIZER_VERSION": SIZER_VERSION,
        "SIZER_ASSET_NAME": sizer.name,
        "SIZER_SHA256": sizer.sha256,
        "SIZER_URL": f"{base}/github/{sizer.name}",
        "SIZER_CNB_URL": f"{base}/cnb/{sizer.name}",
        "SIZER_CNB_SHA256": "",
        "KEPLER_VERSION": KEPLER_VERSION,
        "KEPLER_ASSET_NAME": kepler.name,
        "KEPLER_SHA256": kepler.sha256,
        "KEPLER_URL": f"{base}/github/{kepler.name}",
        "KEPLER_CNB_URL": f"{base}/cnb/{kepler.name}",
        "PDK_NAME": "icsprout55",
        "PDK_VERSION": "v1.10.102",
        "PDK_BASE_ASSET_NAME": pdk_base.name,
        "PDK_BASE_SHA256": pdk_base.sha256,
        "PDK_BASE_URL": f"{base}/github/{pdk_base.name}",
        "PDK_BASE_CNB_URL": f"{base}/cnb/{pdk_base.name}",
        "PDK_BASE_CNB_SHA256": pdk_base.sha256,
        "PDK_TECH_LEF": TECH_LEF,
        "PDK_CELL_LEFS": "\n".join(CELL_LEFS),
        "PDK_ASSET_TABLE": "\n".join(rows),
        "PDK_LIBERTY_FILES": "\n".join(liberty_paths()),
        "NIGHTLY_API_URL": f"{base}/nightly-api",
        "NIGHTLY_GITHUB_URL": f"{base}/github-nightly",
        "NIGHTLY_CNB_URL": f"{base}/cnb-nightly",
        "NIGHTLY_BUNDLE_NAME": NIGHTLY_BUNDLE,
        "NIGHTLY_TAG_RE": NIGHTLY_TAG_RE,
    }
    backend_settings = {
        key: value
        for key, value in mapping.items()
        if key.startswith(("ECC_", "OSS_CAD_", "SIZER_", "KEPLER_")) and key != "ECC_SIZE"
    }
    backend_settings.update(backend or {})
    mapping["BACKEND_SETTINGS"] = "\n".join(
        f"    {key}={shlex.quote(value)}" for key, value in backend_settings.items()
    )
    rendered = template
    for key in PLACEHOLDERS:
        rendered = rendered.replace(f"@{key}@", mapping[key])
    leftover = [key for key in PLACEHOLDERS if f"@{key}@" in rendered]
    if leftover:
        raise RuntimeError(f"unsubstituted installer placeholders: {leftover}")
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered.replace("\r\n", "\n")


def write_installer(text: str, path: Path) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def xdg_env(root: Path, *, extra_path: str = "", shell: str = "/bin/sh") -> dict[str, str]:
    home = root / "home"
    data = root / "data"
    bindir = root / "bin"
    cache = root / "cache"
    config = root / "config"
    for path in (home, data, bindir, cache, config):
        path.mkdir(parents=True, exist_ok=True)
    path_value = os.environ.get("PATH", "/usr/bin:/bin")
    if extra_path:
        path_value = f"{extra_path}:{path_value}"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "XDG_DATA_HOME": str(data),
            "XDG_BIN_HOME": str(bindir),
            "XDG_CACHE_HOME": str(cache),
            "XDG_CONFIG_HOME": str(config),
            "PATH": path_value,
            "SHELL": shell,
        }
    )
    env.pop("ECC_PDK_ROOT", None)
    env.pop("CHIPCOMPILER_ICS55_PDK_ROOT", None)
    env.pop("ECC_WITH_TOOLCHAIN", None)
    env.pop("ECC_DOWNLOAD_SOURCE", None)
    env.pop("ECC_INSTALL_DIR", None)
    env.pop("ECC_INSTALL_COMPLETION", None)
    env.pop("ECC_TEST_COMPLETION_LOG", None)
    env.pop("ECC_TEST_COMPLETION_EXIT", None)
    return env


def write_fake_cmd(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def run_installer(
    installer: Path,
    env: dict[str, str],
    *args: str,
    timeout: int = 120,
    shell: str = "dash",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shell, str(installer), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def roots(env: dict[str, str]) -> tuple[Path, Path, Path, Path]:
    return (
        Path(env["XDG_DATA_HOME"]) / "ecc",
        Path(env["XDG_BIN_HOME"]),
        Path(env["XDG_CACHE_HOME"]) / "ecc",
        Path(env["XDG_CONFIG_HOME"]) / "ecc",
    )


def read_wrapper_env(wrapper: Path, env: dict[str, str]) -> dict[str, str]:
    result = subprocess.run(
        [str(wrapper), "dump-env"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    parsed: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        parsed[key] = value
    return parsed


def fail(message: str) -> None:
    raise AssertionError(message)


class Harness:
    def __init__(self, template: str, work: Path) -> None:
        self.template = template
        self.work = work
        self.assets = build_release_assets()
        self.routes = default_routes(self.assets)
        self.server = start_server(self.routes)
        self.base = server_base(self.server)
        self._n = 0

    def close(self) -> None:
        self.server.shutdown()

    def tmp(self) -> Path:
        self._n += 1
        path = self.work / f"case-{self._n}"
        path.mkdir()
        return path

    def installer(
        self,
        dest: Path,
        *,
        assets: dict[str, PackedAsset] | None = None,
        version: str = "0.1.0-alpha.11",
        ecc_github: str | None = None,
        ecc_cnb: str | None = None,
        backend: dict[str, str] | None = None,
    ) -> Path:
        text = render_installer(
            self.template,
            assets or self.assets,
            self.base,
            version=version,
            ecc_github=ecc_github,
            ecc_cnb=ecc_cnb,
            backend=backend,
        )
        return write_installer(text, dest)

    def add_nightly(
        self,
        tag: str,
        *,
        bundle: bytes | None = None,
        bundle_data: bytes | None = None,
        sidecar_data: bytes | None = None,
        cnb: bool = True,
    ) -> None:
        """Register a nightly release's bundle + sidecar on both sources."""
        if bundle is None and bundle_data is None:
            bundle_data = build_nightly_bundle(tag, manifest=nightly_manifest(tag))
        elif bundle is not None:
            bundle_data = bundle
        assert bundle_data is not None
        name = f"{NIGHTLY_BUNDLE}.tar.gz"
        side = sidecar_data if sidecar_data is not None else sidecar(bundle_data)
        self.routes[f"/github-nightly/{tag}/{name}"] = {"data": bundle_data}
        self.routes[f"/github-nightly/{tag}/{name}.sha256"] = {"data": side}
        if cnb:
            self.routes[f"/cnb-nightly/{tag}/{name}"] = {"data": bundle_data}
            self.routes[f"/cnb-nightly/{tag}/{name}.sha256"] = {"data": side}

    def set_nightly_api(self, tags: list[str]) -> None:
        self.routes["/nightly-api?per_page=20"] = {"data": releases_json(tags)}


def test_syntax(h: Harness) -> None:
    path = h.tmp() / "installer.sh"
    h.installer(path)
    for shell in ("dash", "bash"):
        result = subprocess.run([shell, "-n", str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            fail(f"{shell} -n failed: {result.stderr}")


def test_github_success(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    installer = h.installer(root / "installer.sh")
    result = run_installer(installer, env)
    if result.returncode != 0:
        fail(result.stderr)
    data, bindir, _cache, config = roots(env)
    wrapper = bindir / "ecc"
    if wrapper.read_text().splitlines()[:2] != ["#!/bin/sh", "# ecos-release-wrapper-v1"]:
        fail("wrapper marker missing")
    dumped = read_wrapper_env(wrapper, env)
    if (
        dumped["OSS"]
        or dumped["ECC_PDK_ROOT"]
        or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"]
        or dumped["SIZER_ROOT"]
        or dumped["KEPLER_ROOT"]
        or dumped["YOSYS_PLUGINPATH"]
        or dumped["YOSYS_DATDIR"]
    ):
        fail(f"ecc-only install leaked toolchain env: {dumped}")
    if str(data / "tools" / "ecc-sizer" / SIZER_VERSION / "bin") in dumped["PATH"].split(":"):
        fail("ecc-only install leaked sizer bin onto PATH")
    if str(data / "tools" / "kepler-formal" / KEPLER_VERSION) in dumped["PATH"].split(":"):
        fail("ecc-only install leaked kepler-formal onto PATH")
    receipt = json.loads((config / "ecc-receipt.json").read_text())
    if receipt["binaries"] != ["ecc"] or receipt["version"] != "0.1.0-alpha.11":
        fail(receipt)
    if not (data / "v0.1.0-alpha.11" / "ecc").is_file():
        fail("payload missing")


def test_github_failure_falls_back_to_cnb(h: Harness) -> None:
    h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {"status": 500}
    try:
        root = h.tmp()
        result = run_installer(h.installer(root / "installer.sh"), xdg_env(root))
        if result.returncode != 0:
            fail(result.stderr)
        if "failed to download" not in result.stderr:
            fail(result.stderr)
    finally:
        h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }


def test_forced_source_modes(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    ok = run_installer(installer, xdg_env(root / "gh"), "--download-source", "github")
    if ok.returncode != 0:
        fail(ok.stderr)
    h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {"status": 404}
    try:
        cnb = run_installer(installer, xdg_env(root / "cnb"), "--download-source", "cnb")
        if cnb.returncode != 0:
            fail(cnb.stderr)
        h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {"status": 404}
        failed = run_installer(installer, xdg_env(root / "none"))
        if failed.returncode == 0:
            fail("expected both sources to fail")
    finally:
        h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }
        h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }


def test_checksum_mismatch(h: Harness) -> None:
    h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {"data": b"not-the-archive"}
    h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {"data": b"also-wrong"}
    try:
        root = h.tmp()
        env = xdg_env(root)
        result = run_installer(h.installer(root / "installer.sh"), env)
        if result.returncode == 0 or "checksum mismatch" not in result.stderr:
            fail(result.stderr)
        _data, bindir, _cache, config = roots(env)
        if (bindir / "ecc").exists() or (config / "ecc-receipt.json").exists():
            fail("partial install after checksum mismatch")
    finally:
        h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }
        h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }


def test_unsupported_platform(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    fake = root / "fakebin"
    write_fake_cmd(fake, "uname", '#!/bin/sh\n[ "$1" = -s ] && echo Darwin || echo x86_64\n')
    result = run_installer(installer, xdg_env(root / "os", extra_path=str(fake)))
    if result.returncode == 0 or "os=Darwin" not in result.stderr:
        fail(result.stderr)
    write_fake_cmd(fake, "uname", '#!/bin/sh\n[ "$1" = -s ] && echo Linux || echo aarch64\n')
    result = run_installer(installer, xdg_env(root / "cpu", extra_path=str(fake)))
    if result.returncode == 0 or "cpu=aarch64" not in result.stderr:
        fail(result.stderr)
    write_fake_cmd(fake, "ldd", "#!/bin/sh\necho 'musl libc (aarch64) 1.2.4'\n")
    write_fake_cmd(fake, "uname", '#!/bin/sh\n[ "$1" = -s ] && echo Linux || echo x86_64\n')
    result = run_installer(installer, xdg_env(root / "musl", extra_path=str(fake)))
    if result.returncode == 0 or "libc=musl" not in result.stderr:
        fail(result.stderr)
    write_fake_cmd(fake, "ldd", "#!/bin/sh\necho 'ldd (GNU libc) 2.31'\n")
    result = run_installer(installer, xdg_env(root / "old", extra_path=str(fake)))
    if result.returncode == 0 or "libc_version=2.31" not in result.stderr:
        fail(result.stderr)


def test_unsupported_bitness(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    fake = root / "fakebin"
    real_head = shutil.which("head")
    if real_head is None:
        fail("head not found")
    write_fake_cmd(
        fake,
        "head",
        f"""#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "5" ]; then
  printf '\\177ELF\\001'
  exit 0
fi
exec {real_head} "$@"
""",
    )
    result = run_installer(installer, xdg_env(root, extra_path=str(fake)))
    if result.returncode == 0 or "bitness=32" not in result.stderr:
        fail(result.stderr)


def test_path_guidance(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    profile = Path(env["HOME"]) / ".profile"
    profile.write_text("# keep\n")
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "which is not in PATH" not in result.stderr or "export PATH=" not in result.stderr:
        fail(result.stderr)
    if profile.read_text() != "# keep\n":
        fail("profile mutated")


def test_completion_installed(h: Harness) -> None:
    bash = shutil.which("bash")
    if bash is None:
        fail("bash not found")
    root = h.tmp()
    log = root / "completion.log"
    env = xdg_env(root, shell=bash)
    env["ECC_TEST_COMPLETION_LOG"] = str(log)
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "installed ECC shell completion for bash" not in result.stderr:
        fail(result.stderr)
    if not log.is_file():
        fail("completion installer was not invoked")
    if "parent=bash" not in log.read_text().splitlines():
        fail(log.read_text())


def test_completion_skipped_for_unsupported_shell(h: Harness) -> None:
    dash = shutil.which("dash") or "/bin/sh"
    root = h.tmp()
    log = root / "completion.log"
    env = xdg_env(root, shell=dash)
    env["ECC_TEST_COMPLETION_LOG"] = str(log)
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "Skipping ECC shell completion" not in result.stderr:
        fail(result.stderr)
    if log.exists():
        fail("completion installer ran for an unsupported shell")


def test_completion_opt_out(h: Harness) -> None:
    bash = shutil.which("bash")
    if bash is None:
        fail("bash not found")
    root = h.tmp()
    log = root / "completion.log"
    env = xdg_env(root, shell=bash)
    env["ECC_TEST_COMPLETION_LOG"] = str(log)
    result = run_installer(h.installer(root / "installer.sh"), env, "--no-completion")
    if result.returncode != 0:
        fail(result.stderr)
    if log.exists():
        fail("completion installer ran despite --no-completion")
    if "installed ECC shell completion" in result.stderr:
        fail(result.stderr)


def test_completion_env_opt_out(h: Harness) -> None:
    bash = shutil.which("bash")
    if bash is None:
        fail("bash not found")
    root = h.tmp()
    log = root / "completion.log"
    env = xdg_env(root, shell=bash)
    env["ECC_INSTALL_COMPLETION"] = "0"
    env["ECC_TEST_COMPLETION_LOG"] = str(log)
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if log.exists():
        fail("completion installer ran despite ECC_INSTALL_COMPLETION=0")


def test_completion_failure_keeps_install(h: Harness) -> None:
    bash = shutil.which("bash")
    if bash is None:
        fail("bash not found")
    root = h.tmp()
    env = xdg_env(root, shell=bash)
    env["ECC_TEST_COMPLETION_EXIT"] = "1"
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "could not install ECC shell completion for bash" not in result.stderr:
        fail(result.stderr)
    if not (roots(env)[1] / "ecc").is_file():
        fail("wrapper missing after completion failure")


def test_toolchain_wrapper(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    env["PATH"] = f"{env['XDG_BIN_HOME']}:{env['PATH']}"
    result = run_installer(h.installer(root / "installer.sh"), env, "--with-toolchain")
    if result.returncode != 0:
        fail(result.stderr)
    data, bindir, _cache, _config = roots(env)
    dumped = read_wrapper_env(bindir / "ecc", env)
    oss = data / "tools" / "oss-cad-suite" / "20260827"
    pdk = data / "pdks" / "icsprout55" / "v1.10.102"
    sizer = data / "tools" / "ecc-sizer" / SIZER_VERSION
    kepler = data / "tools" / "kepler-formal" / KEPLER_VERSION
    if (
        dumped["OSS"] != str(oss)
        or dumped["ECC_PDK_ROOT"] != str(pdk)
        or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"] != str(pdk)
        or dumped["SIZER_ROOT"] != str(sizer)
    ):
        fail(dumped)
    if dumped["KEPLER_ROOT"] != str(kepler):
        fail(dumped)
    if str(oss / "bin") in dumped["PATH"].split(":"):
        fail("oss bin leaked onto PATH")
    if str(sizer / "bin") not in dumped["PATH"].split(":"):
        fail("sizer bin missing from wrapper PATH; ECC cannot discover Sizer")
    if str(kepler) not in dumped["PATH"].split(":"):
        fail("kepler-formal wrapper dir missing from wrapper PATH")
    if dumped["YOSYS_PLUGINPATH"] or dumped["YOSYS_DATDIR"]:
        fail(dumped)
    if not (oss / "bin" / "yosys").is_file():
        fail("yosys missing")
    if not (sizer / "bin" / "Sizer").is_file() or not os.access(sizer / "bin" / "Sizer", os.X_OK):
        fail("sizer missing or not executable")
    if not (sizer / "libexec" / "Sizer").is_file():
        fail("sizer libexec payload missing")
    if not (kepler / "kepler-formal").is_file() or not os.access(kepler / "kepler-formal", os.X_OK):
        fail("kepler-formal wrapper missing or not executable")
    if not (kepler / "bin" / "kepler-formal").is_file():
        fail("kepler-formal binary missing")
    for liberty in liberty_paths():
        if (pdk / liberty).stat().st_size <= 0:
            fail(liberty)


def register_backend_assets(h: Harness) -> dict[str, str]:
    # Deliberately differ from every stable pin, including the ECC checksum.
    versions = {"ECC": "9.0.1", "OSS_CAD": "20260101", "SIZER": "9.0.2", "KEPLER": "9.0.3"}
    payloads = {
        "ECC": ("ecc-cli-linux-x86_64.tar.gz", build_ecc_archive(versions["ECC"])),
        "OSS_CAD": ("oss-cad-suite-linux-x64-20260101.tgz", build_oss_archive()),
        "SIZER": (
            "ecc-sizer-9.0.2-linux-x64.tar.gz",
            build_sizer_archive(version=versions["SIZER"]),
        ),
        "KEPLER": (
            "kepler-formal-9.0.3-linux-x86_64.tar.gz",
            build_kepler_archive(version=versions["KEPLER"]),
        ),
    }
    settings = {"ECC_TAG": f"v{versions['ECC']}"}
    for prefix, (name, data) in payloads.items():
        settings[f"{prefix}_VERSION"] = versions[prefix]
        settings[f"{prefix}_ASSET_NAME"] = name
        settings[f"{prefix}_SHA256"] = sha256_bytes(data)
        for source in ("github", "cnb"):
            path = f"/backend/{source}/{name}"
            h.routes[path] = {"data": data}
            key = "GITHUB_URL" if prefix == "ECC" and source == "github" else "URL"
            if source == "cnb":
                key = "CNB_URL"
            settings[f"{prefix}_{key}"] = f"{h.base}{path}"
    return settings


def test_backend_profile(h: Harness) -> None:
    settings = register_backend_assets(h)
    for source in ("auto", "cnb"):
        root = h.tmp()
        env = xdg_env(root)
        requested = len(h.server.requests)
        result = run_installer(
            h.installer(root / "installer.sh", backend=settings),
            env,
            "--backend",
            "--download-source",
            source,
        )
        if result.returncode != 0:
            fail(result.stderr)
        expected_source = "github" if source == "auto" else source
        requests = h.server.requests[requested:]
        if len(requests) != 4 or any(
            not path.startswith(f"/backend/{expected_source}/") for path in requests
        ):
            fail(f"backend must download only its four pinned archives: {requests}")
        data, bindir, _cache, config = roots(env)
        dumped = read_wrapper_env(bindir / "ecc", env)
        expected = {
            "OSS": str(data / "tools/oss-cad-suite/20260101"),
            "SIZER_ROOT": str(data / "tools/ecc-sizer/9.0.2"),
            "KEPLER_ROOT": str(data / "tools/kepler-formal/9.0.3"),
            "ECC_PDK_ROOT": "",
            "CHIPCOMPILER_ICS55_PDK_ROOT": "",
        }
        if any(dumped[key] != value for key, value in expected.items()):
            fail(dumped)
        if any((data / "pdks").rglob("*")):
            fail("backend installed PDK content")
        actual_version = subprocess.check_output(
            [str(bindir / "ecc"), "--version"], env=env, text=True
        ).strip()
        if actual_version != "ecc 9.0.1":
            fail(actual_version)
        receipt = json.loads((config / "ecc-receipt.json").read_text())
        if receipt["version"] != "9.0.1":
            fail(receipt)


def test_backend_switch_from_toolchain(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    installer = h.installer(root / "installer.sh", backend=register_backend_assets(h))
    first = run_installer(installer, env, "--with-toolchain")
    if first.returncode != 0:
        fail(first.stderr)
    data, bindir, _cache, _config = roots(env)
    if "v0.1.0-alpha.11/ecc" not in (bindir / "ecc").read_text():
        fail("backend pins affected the ordinary toolchain install")
    result = run_installer(installer, env, "--backend")
    if result.returncode != 0:
        fail(result.stderr)
    dumped = read_wrapper_env(bindir / "ecc", env)
    if dumped["ECC_PDK_ROOT"] or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"]:
        fail(f"backend reused the previous PDK: {dumped}")
    if not (data / "pdks/icsprout55/v1.10.102" / TECH_LEF).is_file():
        fail("switching profiles removed the previous PDK")


def test_backend_conflicting_flags(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    env = xdg_env(root)
    requested = len(h.server.requests)
    for flags in (
        ("--backend", "--nightly"),
        ("--nightly", "--backend"),
        ("--backend", "--nightly-tag", "v0.1.0-nightly.20261014"),
        ("--backend", "--with-toolchain"),
        ("--with-toolchain", "--backend"),
    ):
        result = run_installer(installer, env, *flags)
        if result.returncode == 0 or "conflicting options: --backend" not in result.stderr:
            fail(result.stderr)
    for key, value in (
        ("ECC_NIGHTLY", "1"),
        ("ECC_NIGHTLY_TAG", "v0.1.0-nightly.20261014"),
        ("ECC_WITH_TOOLCHAIN", "1"),
    ):
        result = run_installer(installer, env | {key: value}, "--backend")
        if result.returncode == 0 or "conflicting options: --backend" not in result.stderr:
            fail(result.stderr)
    if len(h.server.requests) != requested:
        fail("conflicting backend options performed downloads")


def test_backend_checksum_failure_keeps_wrapper(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    settings = register_backend_assets(h)
    installer = h.installer(root / "installer.sh", backend=settings)
    first = run_installer(installer, env)
    if first.returncode != 0:
        fail(first.stderr)
    data, bindir, _cache, config = roots(env)
    before = (bindir / "ecc").read_bytes(), (config / "ecc-receipt.json").read_bytes()
    for source in ("github", "cnb"):
        h.routes[f"/backend/{source}/{settings['SIZER_ASSET_NAME']}"] = {"data": b"corrupt"}
    result = run_installer(installer, env, "--backend")
    if result.returncode == 0 or "checksum" not in result.stderr.lower():
        fail(result.stderr)
    after = (bindir / "ecc").read_bytes(), (config / "ecc-receipt.json").read_bytes()
    if before != after:
        fail("failed backend install changed the active wrapper or receipt")
    if (data / "tools/ecc-sizer/9.0.2").exists():
        fail("backend accepted an archive with the wrong checksum")


def test_ecc_only_upgrade_preserves_toolchain(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    first = h.installer(root / "first.sh")
    if run_installer(first, env, "--with-toolchain").returncode != 0:
        fail("first toolchain install failed")
    second = h.installer(root / "second.sh", version="0.1.0-alpha.12")
    result = run_installer(second, env)
    if result.returncode != 0:
        fail(result.stderr)
    data, bindir, _cache, _config = roots(env)
    dumped = read_wrapper_env(bindir / "ecc", env)
    if not dumped["OSS"].endswith("/tools/oss-cad-suite/20260827"):
        fail(dumped)
    if not dumped["SIZER_ROOT"].endswith(f"/tools/ecc-sizer/{SIZER_VERSION}"):
        fail(dumped)
    if not dumped["KEPLER_ROOT"].endswith(f"/tools/kepler-formal/{KEPLER_VERSION}"):
        fail(dumped)
    if f"/tools/kepler-formal/{KEPLER_VERSION}" not in dumped["PATH"]:
        fail("kepler-formal missing from wrapper PATH after ecc-only upgrade")
    if f"/tools/ecc-sizer/{SIZER_VERSION}/bin" not in dumped["PATH"]:
        fail("sizer bin missing from wrapper PATH after ecc-only upgrade")
    if not (data / "v0.1.0-alpha.11").is_dir() or not (data / "v0.1.0-alpha.12").is_dir():
        fail("version dirs missing")
    if not (data / "tools" / "ecc-sizer" / SIZER_VERSION / "bin" / "Sizer").is_file():
        fail("sizer missing after ecc-only upgrade")


def test_failed_first_install(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    env["ECC_DOWNLOAD_SOURCE"] = "nope"
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode == 0:
        fail("invalid source succeeded")
    _data, bindir, _cache, config = roots(env)
    if (bindir / "ecc").exists() or (config / "ecc-receipt.json").exists():
        fail("failed first install left artifacts")


def test_failed_upgrade_preserves_wrapper(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    first = h.installer(root / "first.sh")
    if run_installer(first, env).returncode != 0:
        fail("first install failed")
    _data, bindir, _cache, config = roots(env)
    wrapper_before = (bindir / "ecc").read_text()
    receipt_before = (config / "ecc-receipt.json").read_text()
    bad = build_ecc_archive("0.1.0-alpha.12", fail=True)
    packed = PackedAsset("ecc-cli-linux-x86_64.tar.gz", bad, sha256_bytes(bad))
    h.routes["/github/ecc-next.tar.gz"] = {"data": bad}
    h.routes["/cnb/ecc-next.tar.gz"] = {"data": bad}
    mutated = dict(h.assets)
    mutated["ecc-cli-linux-x86_64.tar.gz"] = packed
    second = h.installer(
        root / "second.sh",
        assets=mutated,
        version="0.1.0-alpha.12",
        ecc_github=f"{h.base}/github/ecc-next.tar.gz",
        ecc_cnb=f"{h.base}/cnb/ecc-next.tar.gz",
    )
    result = run_installer(second, env)
    if result.returncode == 0:
        fail("failing payload succeeded")
    if (bindir / "ecc").read_text() != wrapper_before or (
        config / "ecc-receipt.json"
    ).read_text() != receipt_before:
        fail("failed upgrade mutated wrapper/receipt")


def test_corrupted_same_version(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    installer = h.installer(root / "installer.sh")
    if run_installer(installer, env).returncode != 0:
        fail("first install failed")
    data, bindir, _cache, _config = roots(env)
    wrapper_before = (bindir / "ecc").read_text()
    target = data / "v0.1.0-alpha.11" / "ecc"
    target.write_text("#!/bin/sh\nexit 1\n")
    target.chmod(target.stat().st_mode | stat.S_IXUSR)
    result = run_installer(installer, env)
    if result.returncode == 0 or "move it aside" not in result.stderr:
        fail(result.stderr)
    if (bindir / "ecc").read_text() != wrapper_before:
        fail("wrapper changed")


def test_three_versions(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    for version in ("0.1.0-alpha.9", "0.1.0-alpha.10", "0.1.0-alpha.11"):
        result = run_installer(h.installer(root / f"{version}.sh", version=version), env)
        if result.returncode != 0:
            fail(result.stderr)
    data, bindir, _cache, _config = roots(env)
    for version in ("v0.1.0-alpha.9", "v0.1.0-alpha.10", "v0.1.0-alpha.11"):
        if not (data / version).is_dir():
            fail(version)
    if "ECC_VERSION='v0.1.0-alpha.11'" not in (bindir / "ecc").read_text():
        fail("wrapper not pointing at latest")


def test_idempotent_reinstall(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    old = h.installer(root / "old.sh", version="0.1.0-alpha.10")
    current = h.installer(root / "cur.sh")
    if run_installer(old, env).returncode != 0 or run_installer(current, env).returncode != 0:
        fail("install failed")
    again = run_installer(current, env)
    if again.returncode != 0:
        fail(again.stderr)
    data, _bindir, _cache, _config = roots(env)
    if not (data / "v0.1.0-alpha.10").is_dir() or not (data / "v0.1.0-alpha.11").is_dir():
        fail("version dirs missing after reinstall")


def test_live_lock(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    data, _bindir, _cache, _config = roots(env)
    data.mkdir(parents=True, exist_ok=True)
    lock = data / ".ecc-install-lock"
    lock.mkdir()
    installer = h.installer(root / "installer.sh")
    blocked = run_installer(installer, env)
    if blocked.returncode == 0 or str(lock) not in blocked.stderr:
        fail(blocked.stderr)
    if (roots(env)[1] / "ecc").exists():
        fail("lock did not block wrapper")
    lock.rmdir()
    retry = run_installer(installer, env)
    if retry.returncode != 0:
        fail(retry.stderr)


def test_receipt_write_failure(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    fake = root / "fakebin"
    real_mv = shutil.which("mv")
    if real_mv is None:
        fail("mv not found")
    write_fake_cmd(
        fake,
        "mv",
        f"""#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    *ecc-receipt.json) exit 1 ;;
  esac
done
exec {real_mv} "$@"
""",
    )
    env["PATH"] = f"{fake}:{env['PATH']}"
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "failed to write install receipt" not in result.stderr:
        fail(result.stderr)
    if not (roots(env)[1] / "ecc").is_file():
        fail("wrapper missing after receipt failure")


def test_stale_receipt_and_unowned_binary(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    _data, bindir, _cache, config = roots(env)
    config.mkdir(parents=True, exist_ok=True)
    (config / "ecc-receipt.json").write_text("{not json")
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    json.loads((config / "ecc-receipt.json").read_text())
    env2 = xdg_env(root / "owned")
    bindir2 = Path(env2["XDG_BIN_HOME"])
    bindir2.mkdir(parents=True, exist_ok=True)
    (bindir2 / "ecc").write_text("#!/bin/sh\necho stolen\n")
    blocked = run_installer(h.installer(root / "owned.sh"), env2)
    if blocked.returncode == 0 or "unowned binary" not in blocked.stderr:
        fail(blocked.stderr)


def test_shadowed_ecc(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    shadow = root / "shadow"
    write_fake_cmd(shadow, "ecc", "#!/bin/sh\necho other\n")
    env["PATH"] = f"{shadow}:{env['XDG_BIN_HOME']}:{env['PATH']}"
    result = run_installer(h.installer(root / "installer.sh"), env)
    if result.returncode != 0:
        fail(result.stderr)
    if "shadowed by" not in result.stderr:
        fail(result.stderr)
    if not (Path(env["XDG_CONFIG_HOME"]) / "ecc" / "ecc-receipt.json").is_file():
        fail("receipt missing")


def test_unexpected_member_type(h: Harness) -> None:
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("ecc")
        payload = b"#!/bin/sh\nexit 0\n"
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, BytesIO(payload))
        fifo = tarfile.TarInfo("fifo")
        fifo.type = tarfile.FIFOTYPE
        tar.addfile(fifo)
        internal = tarfile.TarInfo("_internal/torch/bin/torch_shm_manager")
        blob = b"x"
        internal.size = len(blob)
        internal.mode = 0o755
        tar.addfile(internal, BytesIO(blob))
    data = buffer.getvalue()
    packed = PackedAsset("ecc-cli-linux-x86_64.tar.gz", data, sha256_bytes(data))
    h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {"data": data}
    h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {"data": data}
    try:
        mutated = dict(h.assets)
        mutated["ecc-cli-linux-x86_64.tar.gz"] = packed
        root = h.tmp()
        result = run_installer(h.installer(root / "bad.sh", assets=mutated), xdg_env(root))
        if result.returncode == 0:
            fail("fifo archive accepted")
        if (
            "unexpected filesystem object types" not in result.stderr
            and "smoke tests failed" not in result.stderr
        ):
            fail(result.stderr)
    finally:
        h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }
        h.routes["/cnb/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }


def test_toolchain_failure_keeps_wrapper(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    first = h.installer(root / "first.sh")
    if run_installer(first, env).returncode != 0:
        fail("first install failed")
    wrapper_before = (Path(env["XDG_BIN_HOME"]) / "ecc").read_text()
    bad_oss = build_oss_archive(slang=False)
    packed = PackedAsset("oss-cad-suite-linux-x64-20260827.tgz", bad_oss, sha256_bytes(bad_oss))
    h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"] = {"data": bad_oss}
    h.routes["/cnb/oss-cad-suite-linux-x64-20260827.tgz"] = {"data": bad_oss}
    try:
        mutated = dict(h.assets)
        mutated["oss-cad-suite-linux-x64-20260827.tgz"] = packed
        result = run_installer(
            h.installer(root / "second.sh", assets=mutated), env, "--with-toolchain"
        )
        if result.returncode == 0:
            fail("bad yosys succeeded")
        if (Path(env["XDG_BIN_HOME"]) / "ecc").read_text() != wrapper_before:
            fail("wrapper mutated")
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if not (data / "v0.1.0-alpha.11").is_dir():
            fail("ecc payload missing")
    finally:
        h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"] = {
            "data": h.assets["oss-cad-suite-linux-x64-20260827.tgz"].data
        }
        h.routes["/cnb/oss-cad-suite-linux-x64-20260827.tgz"] = {
            "data": h.assets["oss-cad-suite-linux-x64-20260827.tgz"].data
        }


def test_sizer_bad_layout(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    bad = pack_tar({"ecc-sizer-0.1.0-alpha/README": b"no binaries here\n"}, compression="gz")
    saved_github = h.routes[f"/github/{SIZER_ASSET}"]
    try:
        h.routes[f"/github/{SIZER_ASSET}"] = {"data": bad}
        mutated = dict(h.assets)
        mutated[SIZER_ASSET] = PackedAsset(SIZER_ASSET, bad, sha256_bytes(bad))
        result = run_installer(
            h.installer(root / "installer.sh", assets=mutated), env, "--with-toolchain"
        )
        if result.returncode == 0 or "missing the expected bin/Sizer layout" not in result.stderr:
            fail(result.stderr)
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if (data / "tools" / "ecc-sizer" / SIZER_VERSION).exists():
            fail("partial sizer install survived layout failure")
    finally:
        h.routes[f"/github/{SIZER_ASSET}"] = saved_github


def test_sizer_wrong_version_banner(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    # 0.1.0-alpha.1 satisfies an unanchored "v0.1.0-alpha" substring match,
    # so this pins the exact-token comparison.
    bad = build_sizer_archive(version="0.1.0-alpha.1")
    saved_github = h.routes[f"/github/{SIZER_ASSET}"]
    try:
        h.routes[f"/github/{SIZER_ASSET}"] = {"data": bad}
        mutated = dict(h.assets)
        mutated[SIZER_ASSET] = PackedAsset(SIZER_ASSET, bad, sha256_bytes(bad))
        result = run_installer(
            h.installer(root / "installer.sh", assets=mutated), env, "--with-toolchain"
        )
        if result.returncode == 0 or "ecc-sizer validation failed" not in result.stderr:
            fail(result.stderr)
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if (data / "tools" / "ecc-sizer" / SIZER_VERSION).exists():
            fail("partial sizer install survived banner mismatch")
    finally:
        h.routes[f"/github/{SIZER_ASSET}"] = saved_github


def test_sizer_symlink_rejected(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    bad = build_sizer_symlink_archive()
    saved_github = h.routes[f"/github/{SIZER_ASSET}"]
    try:
        h.routes[f"/github/{SIZER_ASSET}"] = {"data": bad}
        mutated = dict(h.assets)
        mutated[SIZER_ASSET] = PackedAsset(SIZER_ASSET, bad, sha256_bytes(bad))
        result = run_installer(
            h.installer(root / "installer.sh", assets=mutated), env, "--with-toolchain"
        )
        if result.returncode == 0 or "ecc-sizer validation failed" not in result.stderr:
            fail(result.stderr)
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if (data / "tools" / "ecc-sizer" / SIZER_VERSION).exists():
            fail("partial sizer install survived symlink rejection")
    finally:
        h.routes[f"/github/{SIZER_ASSET}"] = saved_github


def test_sizer_root_symlink_rejected(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    bad = build_sizer_root_symlink_archive()
    saved_github = h.routes[f"/github/{SIZER_ASSET}"]
    try:
        h.routes[f"/github/{SIZER_ASSET}"] = {"data": bad}
        mutated = dict(h.assets)
        mutated[SIZER_ASSET] = PackedAsset(SIZER_ASSET, bad, sha256_bytes(bad))
        result = run_installer(
            h.installer(root / "installer.sh", assets=mutated), env, "--with-toolchain"
        )
        if result.returncode == 0 or "ecc-sizer validation failed" not in result.stderr:
            fail(result.stderr)
        dest = Path(env["XDG_DATA_HOME"]) / "ecc" / "tools" / "ecc-sizer" / SIZER_VERSION
        if dest.exists() or dest.is_symlink():
            fail("dangling sizer destination survived root symlink rejection")
    finally:
        h.routes[f"/github/{SIZER_ASSET}"] = saved_github


def test_kepler_bad_layout(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    bad = pack_tar(
        {f"kepler-formal-{KEPLER_VERSION}-linux-x86_64/README": b"no binaries here\n"},
        compression="gz",
    )
    saved_github = h.routes[f"/github/{KEPLER_ASSET}"]
    try:
        h.routes[f"/github/{KEPLER_ASSET}"] = {"data": bad}
        mutated = dict(h.assets)
        mutated[KEPLER_ASSET] = PackedAsset(KEPLER_ASSET, bad, sha256_bytes(bad))
        result = run_installer(
            h.installer(root / "installer.sh", assets=mutated), env, "--with-toolchain"
        )
        if (
            result.returncode == 0
            or "missing the expected kepler-formal wrapper layout" not in result.stderr
        ):
            fail(result.stderr)
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if (data / "tools" / "kepler-formal" / KEPLER_VERSION).exists():
            fail("partial kepler-formal install survived layout failure")
    finally:
        h.routes[f"/github/{KEPLER_ASSET}"] = saved_github


def test_missing_sizer_blocks_toolchain_export(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    first = h.installer(root / "first.sh")
    if run_installer(first, env, "--with-toolchain").returncode != 0:
        fail("first toolchain install failed")
    data, bindir, _cache, _config = roots(env)
    shutil.rmtree(data / "tools" / "ecc-sizer" / SIZER_VERSION)
    second = h.installer(root / "second.sh", version="0.1.0-alpha.12")
    result = run_installer(second, env)
    if result.returncode != 0:
        fail(result.stderr)
    if "without the managed toolchain" not in result.stderr:
        fail(result.stderr)
    dumped = read_wrapper_env(bindir / "ecc", env)
    if (
        dumped["OSS"]
        or dumped["ECC_PDK_ROOT"]
        or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"]
        or dumped["SIZER_ROOT"]
    ):
        fail(f"incomplete toolchain exported: {dumped}")
    if f"/tools/ecc-sizer/{SIZER_VERSION}/bin" in dumped["PATH"]:
        fail("sizer bin exported onto PATH with incomplete toolchain")


def test_conflicting_flags(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    env = xdg_env(root)
    conflict = run_installer(installer, env, "-q", "-v")
    if conflict.returncode == 0 or "conflicting" not in conflict.stderr:
        fail(conflict.stderr)
    env["ECC_INSTALL_DIR"] = "relative/path"
    relative = run_installer(installer, env)
    if relative.returncode == 0 or "absolute path" not in relative.stderr:
        fail(relative.stderr)


def test_cnb_mode_toolchain(h: Harness) -> None:
    saved = dict(h.routes)
    try:
        for name in h.assets:
            h.routes[f"/github/{name}"] = {"status": 404}
        root = h.tmp()
        env = xdg_env(root)
        result = run_installer(
            h.installer(root / "installer.sh"),
            env,
            "--download-source",
            "cnb",
            "--with-toolchain",
        )
        if result.returncode != 0:
            fail(result.stderr)
        no_cnb = [line for line in result.stderr.splitlines() if "no CNB URL" in line]
        if no_cnb:
            fail(result.stderr)
        data = Path(env["XDG_DATA_HOME"]) / "ecc"
        if not (data / "tools" / "oss-cad-suite" / "20260827" / "bin" / "yosys").is_file():
            fail("cnb toolchain missing yosys")
        if not (data / "tools" / "ecc-sizer" / SIZER_VERSION / "bin" / "Sizer").is_file():
            fail("cnb toolchain missing sizer")
        if not (
            data / "tools" / "kepler-formal" / KEPLER_VERSION / "bin" / "kepler-formal"
        ).is_file():
            fail("cnb toolchain missing kepler-formal")
    finally:
        h.routes.clear()
        h.routes.update(saved)


def test_toolchain_github_fallback(h: Harness) -> None:
    saved = dict(h.routes)
    try:
        h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"] = {"status": 500}
        h.routes["/github/icsprout55-pdk-v1.10.102.tar.gz"] = {"status": 500}
        h.routes[f"/github/{SIZER_ASSET}"] = {"status": 500}
        for spec in (*LIBERTY_SPECS, *GDS_SPECS):
            h.routes[f"/github/{spec[0]}"] = {"status": 500}
        root = h.tmp()
        result = run_installer(
            h.installer(root / "installer.sh"), xdg_env(root), "--with-toolchain"
        )
        if result.returncode != 0:
            fail(result.stderr)
        if "failed to download" not in result.stderr:
            fail(result.stderr)
    finally:
        h.routes.clear()
        h.routes.update(saved)


def test_redirect_stall_falls_back(h: Harness) -> None:
    h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {"redirect": f"{h.base}/stall/ecc"}
    h.routes["/stall/ecc"] = {"data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data, "stall": 35}
    try:
        root = h.tmp()
        result = run_installer(h.installer(root / "stall.sh"), xdg_env(root), timeout=90)
        if result.returncode != 0:
            fail(result.stderr)
    finally:
        h.routes.pop("/stall/ecc", None)
        h.routes["/github/ecc-cli-linux-x86_64.tar.gz"] = {
            "data": h.assets["ecc-cli-linux-x86_64.tar.gz"].data
        }


def test_bash_install(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(h.installer(root / "installer.sh"), env, shell="bash")
    if result.returncode != 0:
        fail(result.stderr)
    if not (roots(env)[1] / "ecc").is_file():
        fail("bash install missing wrapper")


def test_github_base_url(h: Harness) -> None:
    root = h.tmp()
    env = xdg_env(root)
    env["ECC_GITHUB_BASE_URL"] = h.base
    installer = h.installer(
        root / "installer.sh",
        ecc_github="https://github.com/github/ecc-cli-linux-x86_64.tar.gz",
    )
    result = run_installer(installer, env, "--download-source", "github")
    if result.returncode != 0:
        fail(result.stderr)
    if not (roots(env)[1] / "ecc").is_file():
        fail("proxied GitHub download did not install")


def test_nightly_latest(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261014.2"
    h.add_nightly(tag)
    # Scrambled order, a same-day rerun suffix, and a stable tag that must be
    # filtered out (no bundle is registered for it, so picking it would fail).
    h.set_nightly_api(["v0.1.0-nightly.20261014", tag, "v0.1.0", "v0.1.0-nightly.20261009"])
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(h.installer(root / "installer.sh"), env, "--nightly")
    if result.returncode != 0:
        fail(result.stderr)
    if "will not export CHIPCOMPILER_OSS_CAD_DIR" not in result.stderr:
        fail(result.stderr)
    data, bindir, _cache, config = roots(env)
    tree = data / "nightly" / tag
    if not (tree / "ecc" / "ecc").is_file():
        fail("nightly ecc payload missing")
    if not (tree / "ecc-sizer" / "bin" / "Sizer").is_file():
        fail("nightly sizer missing")
    if not (tree / "kepler-formal" / "bin" / "kepler-formal").is_file():
        fail("nightly kepler-formal missing")
    if not (tree / "pdk" / TECH_LEF).is_file():
        fail("nightly pdk missing")
    if (tree / "studio").exists():
        fail("studio AppImage must not be installed")
    if not (tree / "ecos-manifest.toml").is_file():
        fail("installed tree must keep its manifest")
    dumped = read_wrapper_env(bindir / "ecc", env)
    pdk = str(tree / "pdk")
    if dumped["ECC_PDK_ROOT"] != pdk or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"] != pdk:
        fail(dumped)
    if dumped["SIZER_ROOT"] != str(tree / "ecc-sizer"):
        fail(dumped)
    if dumped["KEPLER_ROOT"] != str(tree / "kepler-formal"):
        fail(dumped)
    if dumped["OSS"]:
        fail(f"no stable toolchain installed, OSS must be empty: {dumped}")
    for entry in (str(tree / "ecc-sizer" / "bin"), str(tree / "kepler-formal")):
        if entry not in dumped["PATH"].split(":"):
            fail(f"{entry} missing from wrapper PATH")
    receipt = json.loads((config / "ecc-receipt.json").read_text())
    if receipt["version"] != tag:
        fail(receipt)


def test_nightly_pinned_tag_skips_api(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261015"
    h.add_nightly(tag)
    # A pinned tag must not consult the releases API at all.
    h.routes["/nightly-api?per_page=20"] = {"status": 500}
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(h.installer(root / "installer.sh"), env, "--nightly-tag", tag)
    if result.returncode != 0:
        fail(result.stderr)
    data, _bindir, _cache, _config = roots(env)
    if not (data / "nightly" / tag / "ecc" / "ecc").is_file():
        fail("pinned nightly payload missing")


def test_nightly_api_failure(h: Harness) -> None:
    h.routes["/nightly-api?per_page=20"] = {"status": 500}
    root = h.tmp()
    result = run_installer(h.installer(root / "installer.sh"), xdg_env(root), "--nightly")
    if result.returncode == 0 or "--nightly-tag" not in result.stderr:
        fail(result.stderr)


def test_nightly_bad_tag(h: Harness) -> None:
    root = h.tmp()
    installer = h.installer(root / "installer.sh")
    bad = run_installer(installer, xdg_env(root), "--nightly-tag", "v0.1.0")
    if bad.returncode == 0 or "invalid --nightly-tag" not in bad.stderr:
        fail(bad.stderr)
    env = xdg_env(root / "env")
    env["ECC_NIGHTLY_TAG"] = "nightly.20261015"
    bad_env = run_installer(installer, env)
    if bad_env.returncode == 0 or "invalid --nightly-tag" not in bad_env.stderr:
        fail(bad_env.stderr)


def test_nightly_checksum_mismatch(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261016"
    h.add_nightly(tag, sidecar_data=sidecar(b"not the bundle"))
    root = h.tmp()
    result = run_installer(h.installer(root / "installer.sh"), xdg_env(root), "--nightly-tag", tag)
    if result.returncode == 0 or "checksum mismatch" not in result.stderr:
        fail(result.stderr)


def test_nightly_missing_manifest(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261017"
    h.add_nightly(tag, bundle=build_nightly_bundle(tag, manifest=None))
    root = h.tmp()
    result = run_installer(h.installer(root / "installer.sh"), xdg_env(root), "--nightly-tag", tag)
    if result.returncode == 0 or "no ecos-manifest.toml" not in result.stderr:
        fail(result.stderr)


def test_nightly_manifest_tag_mismatch(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261018"
    bundle = build_nightly_bundle(tag, manifest=nightly_manifest("v0.1.0-nightly.20261017"))
    h.add_nightly(tag, bundle=bundle)
    root = h.tmp()
    result = run_installer(h.installer(root / "installer.sh"), xdg_env(root), "--nightly-tag", tag)
    if result.returncode == 0 or "does not match the requested" not in result.stderr:
        fail(result.stderr)


def test_nightly_manifest_pdk_tampered(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261019"
    # The manifest lists the full PDK file set but the bundle omits it.
    bundle = build_nightly_bundle(tag, manifest=nightly_manifest(tag), drop_pdk_files=True)
    h.add_nightly(tag, bundle=bundle)
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(h.installer(root / "installer.sh"), env, "--nightly-tag", tag)
    if result.returncode == 0 or "PDK validation failed" not in result.stderr:
        fail(result.stderr)
    data = roots(env)[0]
    if (data / "nightly" / tag).exists():
        fail("partial nightly install survived PDK validation failure")
    if list(data.glob(".ecc-staging.*")):
        fail("rejected install leaked a staging directory")


def test_nightly_pdk_path_with_space(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261025"
    # Manifest array elements keep their boundaries even with spaces (the
    # parser accumulates one element per line, never space-joined).
    spaced = "IP/STD_cell/a b/cell.lef"
    cells = (*CELL_LEFS, spaced)
    bundle = build_nightly_bundle(
        tag,
        manifest=nightly_manifest(tag, cell_lefs=cells),
        extra_members={f"pdk/{spaced}": b"MACRO T ;\nEND T\n"},
    )
    h.add_nightly(tag, bundle=bundle)
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(h.installer(root / "installer.sh"), env, "--nightly-tag", tag)
    if result.returncode != 0:
        fail(result.stderr)
    if not (roots(env)[0] / "nightly" / tag / "pdk" / spaced).is_file():
        fail("space-containing PDK path missing after install")


def test_nightly_prune_only_after_wrapper_switch(h: Harness) -> None:
    tag1 = "v0.1.0-nightly.20261026"
    tag2 = "v0.1.0-nightly.20261027"
    h.add_nightly(tag1)
    h.add_nightly(tag2)
    root = h.tmp()
    env = xdg_env(root)
    installer = h.installer(root / "installer.sh")
    if run_installer(installer, env, "--nightly-tag", tag1).returncode != 0:
        fail("first nightly install failed")
    # Poison the stable OSS CAD Suite so --with-toolchain fails after the
    # nightly tree is installed: tag1 must survive and the wrapper must stay.
    saved = dict(h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"])
    h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"] = {"status": 500}
    h.routes["/cnb/oss-cad-suite-linux-x64-20260827.tgz"] = {"status": 500}
    try:
        result = run_installer(installer, env, "--nightly-tag", tag2, "--with-toolchain")
        if result.returncode == 0:
            fail("poisoned OSS CAD Suite download succeeded")
    finally:
        h.routes["/github/oss-cad-suite-linux-x64-20260827.tgz"] = saved
        h.routes["/cnb/oss-cad-suite-linux-x64-20260827.tgz"] = {
            "data": h.assets["oss-cad-suite-linux-x64-20260827.tgz"].data
        }
    data, bindir, _cache, _config = roots(env)
    if not (data / "nightly" / tag1 / "ecc" / "ecc").is_file():
        fail("previous nightly pruned before the wrapper switched")
    if not (data / "nightly" / tag2 / "ecc" / "ecc").is_file():
        fail("new nightly missing after failed toolchain step")
    if f"nightly/{tag1}/ecc/ecc" not in (bindir / "ecc").read_text():
        fail("wrapper no longer points at the surviving nightly")


def test_nightly_reuse_and_prune(h: Harness) -> None:
    tag1 = "v0.1.0-nightly.20261020"
    tag2 = "v0.1.0-nightly.20261021"
    h.add_nightly(tag1)
    h.add_nightly(tag2)
    root = h.tmp()
    env = xdg_env(root)
    installer = h.installer(root / "installer.sh")
    if run_installer(installer, env, "--nightly-tag", tag1).returncode != 0:
        fail("first nightly install failed")
    again = run_installer(installer, env, "--nightly-tag", tag1)
    if again.returncode != 0 or "reusing existing nightly" not in again.stderr:
        fail(again.stderr)
    moved = run_installer(installer, env, "--nightly-tag", tag2)
    if moved.returncode != 0:
        fail(moved.stderr)
    if f"removing old nightly {tag1}" not in moved.stderr:
        fail(moved.stderr)
    data, bindir, _cache, _config = roots(env)
    if (data / "nightly" / tag1).exists():
        fail("old nightly tree not pruned")
    if not (data / "nightly" / tag2 / "ecc" / "ecc").is_file():
        fail("new nightly tree missing")
    wrapper = (bindir / "ecc").read_text()
    if f"nightly/{tag2}/ecc/ecc" not in wrapper:
        fail(wrapper)


def test_nightly_reuses_stable_oss(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261022"
    h.add_nightly(tag)
    root = h.tmp()
    env = xdg_env(root)
    if run_installer(h.installer(root / "stable.sh"), env, "--with-toolchain").returncode != 0:
        fail("stable toolchain install failed")
    result = run_installer(h.installer(root / "nightly.sh"), env, "--nightly-tag", tag)
    if result.returncode != 0:
        fail(result.stderr)
    if "existing OSS CAD Suite 20260827" not in result.stderr:
        fail(result.stderr)
    data, bindir, _cache, _config = roots(env)
    dumped = read_wrapper_env(bindir / "ecc", env)
    if dumped["OSS"] != str(data / "tools" / "oss-cad-suite" / "20260827"):
        fail(dumped)
    pdk = str(data / "nightly" / tag / "pdk")
    if dumped["ECC_PDK_ROOT"] != pdk or dumped["CHIPCOMPILER_ICS55_PDK_ROOT"] != pdk:
        fail(dumped)


def test_nightly_with_toolchain(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261023"
    h.add_nightly(tag)
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(
        h.installer(root / "installer.sh"),
        env,
        "--nightly-tag",
        tag,
        "--with-toolchain",
    )
    if result.returncode != 0:
        fail(result.stderr)
    data, bindir, _cache, _config = roots(env)
    if not (data / "tools" / "oss-cad-suite" / "20260827" / "bin" / "yosys").is_file():
        fail("stable OSS CAD Suite missing")
    # The pinned stable sizer/kepler/PDK must not be installed in nightly mode.
    if (data / "tools" / "ecc-sizer").exists():
        fail("stable sizer installed in nightly mode")
    if (data / "pdks").exists():
        fail("stable PDK installed in nightly mode")
    dumped = read_wrapper_env(bindir / "ecc", env)
    if dumped["OSS"] != str(data / "tools" / "oss-cad-suite" / "20260827"):
        fail(dumped)
    if dumped["SIZER_ROOT"] != str(data / "nightly" / tag / "ecc-sizer"):
        fail(dumped)


def test_nightly_cnb_source(h: Harness) -> None:
    tag = "v0.1.0-nightly.20261024"
    h.add_nightly(tag)
    # Poison the GitHub bundle: if the installer used it, the cnb sidecar's
    # checksum would reject it.
    h.routes[f"/github-nightly/{tag}/{NIGHTLY_BUNDLE}.tar.gz"] = {"data": b"wrong"}
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(
        h.installer(root / "installer.sh"),
        env,
        "--download-source",
        "cnb",
        "--nightly-tag",
        tag,
    )
    if result.returncode != 0:
        fail(result.stderr)
    data, _bindir, _cache, _config = roots(env)
    if not (data / "nightly" / tag / "ecc" / "ecc").is_file():
        fail("cnb nightly payload missing")


def test_nightly_cnb_fallback_to_github(h: Harness) -> None:
    # The CNB mirror keeps only the latest nightly: a pinned older tag 404s
    # there, and cnb mode must fall back to GitHub (byte-identical assets).
    tag = "v0.1.0-nightly.20261028"
    h.add_nightly(tag)
    h.routes[f"/cnb-nightly/{tag}/{NIGHTLY_BUNDLE}.tar.gz"] = {"status": 404}
    h.routes[f"/cnb-nightly/{tag}/{NIGHTLY_BUNDLE}.tar.gz.sha256"] = {"status": 404}
    root = h.tmp()
    env = xdg_env(root)
    result = run_installer(
        h.installer(root / "installer.sh"),
        env,
        "--download-source",
        "cnb",
        "--nightly-tag",
        tag,
    )
    if result.returncode != 0:
        fail(result.stderr)
    if not (roots(env)[0] / "nightly" / tag / "ecc" / "ecc").is_file():
        fail("github-fallback nightly payload missing")


CASES = [
    test_syntax,
    test_github_success,
    test_github_failure_falls_back_to_cnb,
    test_forced_source_modes,
    test_checksum_mismatch,
    test_unsupported_platform,
    test_unsupported_bitness,
    test_path_guidance,
    test_completion_installed,
    test_completion_skipped_for_unsupported_shell,
    test_completion_opt_out,
    test_completion_env_opt_out,
    test_completion_failure_keeps_install,
    test_toolchain_wrapper,
    test_backend_profile,
    test_backend_switch_from_toolchain,
    test_backend_conflicting_flags,
    test_backend_checksum_failure_keeps_wrapper,
    test_ecc_only_upgrade_preserves_toolchain,
    test_failed_first_install,
    test_failed_upgrade_preserves_wrapper,
    test_corrupted_same_version,
    test_three_versions,
    test_idempotent_reinstall,
    test_live_lock,
    test_receipt_write_failure,
    test_stale_receipt_and_unowned_binary,
    test_shadowed_ecc,
    test_unexpected_member_type,
    test_toolchain_failure_keeps_wrapper,
    test_sizer_bad_layout,
    test_sizer_wrong_version_banner,
    test_sizer_symlink_rejected,
    test_sizer_root_symlink_rejected,
    test_kepler_bad_layout,
    test_missing_sizer_blocks_toolchain_export,
    test_conflicting_flags,
    test_cnb_mode_toolchain,
    test_toolchain_github_fallback,
    test_redirect_stall_falls_back,
    test_bash_install,
    test_github_base_url,
    test_nightly_latest,
    test_nightly_pinned_tag_skips_api,
    test_nightly_api_failure,
    test_nightly_bad_tag,
    test_nightly_checksum_mismatch,
    test_nightly_missing_manifest,
    test_nightly_manifest_tag_mismatch,
    test_nightly_manifest_pdk_tampered,
    test_nightly_pdk_path_with_space,
    test_nightly_prune_only_after_wrapper_switch,
    test_nightly_reuse_and_prune,
    test_nightly_reuses_stable_oss,
    test_nightly_with_toolchain,
    test_nightly_cnb_source,
    test_nightly_cnb_fallback_to_github,
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--template", required=True)
    args = parser.parse_args()
    template = Path(args.template).read_text()
    work = Path(tempfile.mkdtemp(prefix="ecc-e2e-"))
    harness = Harness(template, work)
    failed = 0
    try:
        for case in CASES:
            try:
                case(harness)
                print(f"ok {case.__name__}", flush=True)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {case.__name__}: {exc}", file=sys.stderr, flush=True)
    finally:
        harness.close()
    if failed:
        print(f"{failed} failed", file=sys.stderr)
        return 1
    print(f"{len(CASES)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
