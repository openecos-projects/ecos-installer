"""Build disjoint ics55-v2 payloads. Existing CCS archives are referenced only."""

import argparse
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ecos_archive import checked_path, pack, staging, write_json

VTS = ("HVT", "LVT", "SVT")
CORE = {"ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c"}
STA = {"ss_v1p08_-40c", "ff_v1p32_125c"}
CORNERS = {
    f"{pv}_{t}c" for pv in ("ss_v0p9", "ss_v1p08", "ff_v1p1", "ff_v1p32") for t in (-40, 125, 85)
} | {f"tt_v{v}_{t}c" for v in ("1p0", "1p2") for t in (25, 85)}
GDS = ("IC055L_GPIO3P3V_CDG_6M_0901", "IC055L_PAD_1P6M_5IM_T4M2")
RELEASE = "v2-2026.10.28"
RELEASES = "https://github.com/openecos-projects/icsprout55-pdk/releases"


def checksums(path, pin=None):
    result = {}
    if not path.is_file():
        raise ValueError(f"missing PDK manifest: {path}")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if pin is not None and pin != digest:
        raise ValueError(f"SHA_MISMATCH: {path.name}")
    for line in raw.decode().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)
        if not match or match[2] in result:
            raise ValueError(f"invalid or duplicate checksum in {path}: {line}")
        checked_path(match[2])
        result[match[2]] = match[1]
    return result, digest


def load_manifests(root, files_pin, ccs_pin):
    split = any((root / "sha256").glob("release-*.sha256"))
    if split and any(root.glob("release-*.sha256")):
        raise ValueError("ambiguous PDK manifests")
    if not split and ccs_pin is not None:
        raise ValueError("--release-ccs-lib-files-sha256 requires split sha256/ manifests")
    directory = root / "sha256" if split else root
    digests = {}
    files, digests["release_files_sha256"] = checksums(
        directory / "release-files.sha256", files_pin
    )
    assets, digests["release_assets_sha256"] = checksums(directory / "release-assets.sha256")
    if split:
        for target, kind, pin in ((files, "files", ccs_pin), (assets, "archives", None)):
            name = f"release-ccs-lib-{kind}.sha256"
            ccs, digests[f"release_ccs_lib_{kind}_sha256"] = checksums(directory / name, pin)
            if overlap := target.keys() & ccs.keys():
                raise ValueError(f"duplicate PDK checksum in {name}: {min(overlap)}")
            target.update(ccs)
    return files, assets, digests


def layout():
    """Whitelist complete paths, including Vt, model and directory agreement."""
    tiers: dict[str, dict[str, str]] = {
        key: {} for key in ("gds", "nldm-core", "nldm-sta", "nldm-extra")
    }
    for io in GDS:
        tiers["gds"][f"IP/IO/gds/{io}.gds"] = "ICsprout_55LLULP1225_IO_0901_gds.tar.bz2"
    ccs: dict[str, dict] = {}
    for vt in VTS:
        group = f"ICsprout55_SC9T_BASIC_{vt}"
        root = f"IP/STD_cell/{group}"
        cell = f"ICsprout55_9T{vt}"
        tiers["gds"][f"{root}/gds/{cell}_basic.gds"] = f"{group}_gds.tar.bz2"
        for corner in sorted(CORNERS):
            tier = "core" if corner in CORE else "sta" if corner in STA else "extra"
            base = f"{root}/liberty/{cell}_{corner}_basic"
            tiers["nldm-" + tier][base + "_nldm.lib"] = f"{group}_liberty_nldm.tar.bz2"
            process = corner[:2]
            key = f"pdk_pkg:ics55-9t-ccs-{vt.lower()}-{process}"
            item = ccs.setdefault(
                key, dict(archive_name=f"{group}_liberty_ccs_{process}.tar.bz2", files=[])
            )
            item["files"].append(base + "_ccs.lib")
    return tiers, ccs


def build(args, out):
    hashes, origins, digests = load_manifests(
        args.manifests or args.root, args.release_files_sha256, args.release_ccs_lib_files_sha256
    )
    tiers, ccs = layout()
    required = {path for tier in tiers.values() for path in tier}
    required.update(path for group in ccs.values() for path in group["files"])
    if required != hashes.keys():
        raise ValueError(
            f"unexpected ics55-v2 release-files set: {sorted(required ^ hashes.keys())}"
        )

    sources = {}
    for name in sorted(
        {n for tier in tiers.values() for n in tier.values()}
        | {group["archive_name"] for group in ccs.values()}
    ):
        sources[name] = dict(
            archive_sha256=origins[name], url=f"{RELEASES}/download/{args.release}/{name}"
        )
    for group in ccs.values():
        group.update(sources[group["archive_name"]])
        group["files"] = {p: hashes[p] for p in group["files"]}

    def derive(key):
        name = "ics55-9t-" + key
        meta = pack(
            args.root, tiers[key], out / (name + ".tar.bz2"), expected=hashes, readonly=True
        )
        mirrors = [
            dict(
                mirror_id=k,
                url=f"{v.rstrip('/')}/v1/objects/sha256/{meta['archive_sha256']}/{meta['archive_name']}",
            )
            for k, v in args.mirror
        ]
        meta.update(
            kind="pdk_pkg",
            version=args.release,
            license=args.license,
            mirrors=mirrors,
            source_url=f"{RELEASES}/tag/{args.release}",
        )
        if args.third_party_notices:
            meta["third_party_notices"] = args.third_party_notices
        return "pdk_pkg:" + name, meta

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        components = dict(pool.map(derive, tiers))
    ordered = ["pdk_pkg:icsprout55-base", *components]
    profiles = {
        "ics55-9t-lite": ordered[:3],
        "ics55-9t-standard": ordered[:4],
        "ics55-9t-full": ordered,
        "ics55-9t-ccs": sorted(ccs),
    }
    write_json(
        out / "snapshot-fragment.json",
        dict(
            schema_version=1,
            components=components,
            pdk_profiles=profiles,
            compatibility=dict(
                pdk_schema="ics55-v2",
                default_pdk_profile="ics55-9t-standard",
                pdk_supported_profiles=list(profiles),
            ),
        ),
    )
    write_json(
        out / "provenance.json",
        dict(
            release=args.release,
            sources=sources,
            ccs=ccs,
            **digests,
            derived={"pdk_pkg:ics55-9t-" + k: v for k, v in tiers.items()},
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="extracted PDK root containing IP/")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--manifests", type=Path, help="trusted PDK checkout with manifests in sha256/ or at root"
    )
    parser.add_argument("--release", default=RELEASE)
    parser.add_argument(
        "--release-files-sha256", help="pin the trusted release-files.sha256 itself"
    )
    parser.add_argument(
        "--release-ccs-lib-files-sha256", help="pin sha256/release-ccs-lib-files.sha256"
    )
    parser.add_argument("--third-party-notices", help="reviewed THIRD_PARTY_NOTICES reference")
    parser.add_argument(
        "--license", required=True, help="reviewed license expression for these assets"
    )
    parser.add_argument(
        "--mirror", nargs=2, action="append", default=[], metavar=("ID", "BASE_URL")
    )
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    with staging(args.output) as out:
        build(args, out)


if __name__ == "__main__":
    main()
