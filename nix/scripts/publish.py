"""Build a candidate, gate the combination, then promote immutable-first to R2 and Pages."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from envelope import (
    digest,
    load,
    now,
    read_channel,
    read_snapshot,
    revision,
    sign,
    verify,
    write,
)
from objects import (
    check,
    exists,
    fetch,
    fetch_origin,
    freeze,
    hash_stream,
    https,
    object_key,
    prune,
    readback,
    routes,
    transfer,
)
from snapshot import alpha_plan, compose, prepare_slim, suite_lock

GATES = (
    "synthesis",
    "read_slang",
    "abc",
    "placement",
    "cts",
    "routing",
    "rcx",
    "sta",
    "kepler_lec",
    "harden_gds_merge",
    "kepler_dependencies_audit",
    "klayout_gpl_audit",
    "placeopt_opensta_gpl_audit",
)
MIRRORS = Path(__file__).with_name("mirrors.json")
MUTABLE_CONTROL_KEYS = (
    "v1/channels/alpha.json",
    "v1/channels/stable.json",
    "v1/channels/nightly.json",
    "v1/compat/nightly-releases.json",
    "v1/mirrors.json",
)
BOOTSTRAP_KEYS = (
    "v1/bootstrap/ecosup-linux-x86_64",
    "v1/bootstrap/ecosup-linux-x86_64.sha256",
)


def previous(site, channel, root):
    if not (site / f"v1/channels/{channel}.json").exists():
        return {}, {}
    return read_channel(site, channel, root, allow_expired=True)


def sign_routes(site, root, key, config):
    routes(config)
    path = site / "v1/mirrors.json"
    floor = (
        verify(load(path), root, "mirrors", "mirrors", allow_expired=True)["version"]
        if path.exists()
        else 0
    )
    write(path, sign("mirrors", config | revision(floor, now()), root, *key, floor=floor))
    return [path]


def compatibility_release(snap):
    version = (
        snap["provenance"]
        .get("tools", {})
        .get("ecc", {})
        .get("version", snap["compatibility"]["ecc_version"])
    )
    commit = snap["compatibility"]["ecc_commit"]
    return {
        "tag_name": snap["release_tag"],
        "draft": False,
        "prerelease": True,
        "body": f"ecc-version: {version}\necc-commit: {commit}\n",
    }


def point(site, snap, old, root, key, *, renew=False, candidate=False):
    channel = snap["channel"]
    sha = digest(snap)
    rel = f"v1/snapshots/{sha}.json"
    history = old.get("history", []).copy()
    files = []
    if old and not renew:
        history.insert(
            0, {k: old["latest"][k] for k in ("tag", "snapshot_digest", "snapshot_path")}
        )
    if any(p["tag"] == snap["release_tag"] for p in history):
        raise ValueError("release tag already bound")
    if not renew:
        write(site / rel, sign("snapshot", snap, root, *key), immutable=True)
        files.append(site / rel)
    info = snap["compatibility"]
    latest = {
        "tag": snap["release_tag"],
        "snapshot_digest": sha,
        "snapshot_path": rel,
        "ecc_version": info["ecc_version"],
        "ecc_commit": info["ecc_commit"],
    }
    floor = old.get("version", 0)
    pointer = dict(
        channel=channel,
        latest=latest,
        history=history,
        min_ecosup_version="0.1.0",
        **revision(floor, now()),
    )
    doc = sign("channel", pointer, root, *key, floor=floor)
    if channel == "nightly" and not (renew or candidate):
        releases = [compatibility_release(snap)]
        for item in history:
            # v1 history entries carry only tag, path and digest. Reconstruct
            # the legacy body from the exact immutable release, never HEAD.
            historical = read_snapshot(site, item, root, "nightly")
            releases.append(compatibility_release(historical))
        path = site / "v1/compat/nightly-releases.json"
        write(path, releases)
        files.append(path)
    for name in ["alpha", "stable"] if channel == "alpha" else ["nightly"]:
        path = site / f"v1/channels/{name}.json"
        write(path, doc)
        read_channel(site, name, root)
        files.append(path)
    return files


def combination(site, snap, report):
    image = os.environ["GCD_GATE_IMAGE"]
    if not re.fullmatch(r"[\w./:-]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("pin the release acceptance image by digest")
    # Only the candidate public site is mounted. No host tool paths or credentials.
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "-e",
            "HOME=/tmp/home",
            # UID 1001 may be missing from /etc/passwd, so provide a username for getpass.getuser().
            "-e",
            "USER=ecos",
            "-e",
            "LOGNAME=ecos",
            "-e",
            "XDG_DATA_HOME=/tmp/data",
            "-e",
            "XDG_CACHE_HOME=/tmp/cache",
            "-e",
            "XDG_STATE_HOME=/tmp/state",
            "-e",
            "XDG_CONFIG_HOME=/tmp/config",
            "-e",
            "PATH=/usr/bin:/bin",
            "-v",
            f"{site.resolve()}:/candidate:ro",
            "-v",
            f"{report.resolve()}:/report",
            image,
            snap["channel"],
            snap["release_tag"],
            digest(snap),
        ],
        check=True,
    )
    if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in report.rglob("*")):
        raise ValueError("unsafe compliance artifact")
    result = load(report / "result.json")
    if result["snapshot_digest"] != digest(snap) or any(
        result.get(stage) is not True for stage in GATES
    ):
        raise ValueError("combination or compliance gate failed")
    if result["compatibility"] != snap["compatibility"]:
        raise ValueError("ecc version --json differs from candidate")
    if not load(report / "sbom.spdx.json").get("packages"):
        raise ValueError("empty SPDX inventory")
    for directory in ("licenses", "sources"):
        if not any(p.is_file() and p.stat().st_size for p in (report / directory).rglob("*")):
            raise ValueError(f"missing {directory}")


def compliance(report, snap):
    write(report / "manifest.json", snap)
    write(report / "provenance.json", snap["provenance"])
    with (report / "THIRD_PARTY_NOTICES").open("w") as notices:
        for cid, c in sorted(snap["components"].items()):
            print(cid, c["version"], c["license"], c["archive_sha256"], file=notices)
        print(
            "See result.json, licenses/ and sources/ for the Kepler Formal (Apache-2.0) "
            "dependency audit and the KLayout (GPL-3.0-or-later) and ECC PlaceOpt / OpenSTA "
            "(GPL-3.0-or-later) integration reviews.",
            file=notices,
        )


def file_identity(path):
    with path.open("rb") as stream:
        return hash_stream(stream)


def check_origin(key, expected):
    with tempfile.TemporaryDirectory() as tmp:
        check(fetch_origin("cn-oss", key, Path(tmp) / "origin"), expected)


def check_control_copy(site, config, mode):
    # The protected Pages branch is our version ledger. Refuse to advance
    # from a missing/stale checkout after a partial R2 or Pages deployment.
    paths = {
        "alpha": ["channels/alpha", "channels/stable"],
        "nightly": ["channels/nightly"],
        "mirrors": ["mirrors"],
    }
    for name in paths[mode]:
        relative = f"v1/{name}.json"
        path = site / relative
        expected = file_identity(path) if path.exists() else {}
        if not exists("cn-oss", relative):
            if not expected:
                continue
            if mode != "mirrors":
                raise ValueError(
                    f"cn-oss missing {relative} while gh-pages ledger exists; run sync-r2 --apply first"
                )
            print(
                f"Warning: cn-oss missing {relative}; proceeding from gh-pages ledger",
                file=sys.stderr,
            )
            continue
        if not expected:
            raise ValueError(f"missing version ledger for {relative}")
        check_origin(relative, expected)


def verified_snapshot(path, root):
    doc = load(path)
    role = "nightly" if doc["payload"]["channel"] == "nightly" else "stable"
    snap = verify(doc, root, "snapshot", role)
    if path.stem != digest(snap):
        raise ValueError("incorrect snapshot digest")
    return snap


def valid_bootstrap(info, name, checksum):
    return (
        info["size"] > 0 and checksum.read_bytes() == f"{info['archive_sha256']}  {name}\n".encode()
    )


def backfill_manifest(site, root, route):
    """Check every signed reference and local file before the first transfer."""
    channels = sorted((site / "v1/channels").glob("*.json"))
    for path in channels:
        if path.stem not in {"alpha", "stable", "nightly"}:
            raise ValueError(f"unknown channel {path.stem}")
        pointer, _ = read_channel(site, path.stem, root)
        role = "nightly" if path.stem == "nightly" else "stable"
        for item in pointer.get("history", []):
            read_snapshot(site, item, root, role)

    snapshots = sorted((site / "v1/snapshots").glob("*.json"))
    components = {}
    identity = ("archive_sha256", "size", "chunk_size", "chunk_sha256s")
    for path in snapshots:
        snap = verified_snapshot(path, root)
        for comp in snap["components"].values():
            key = object_key(route, comp)
            # Historical snapshots can list different subsets of the same mirrors.
            prior = components.setdefault(key, comp | {"mirrors": {}})
            if any(prior[field] != comp[field] for field in identity):
                raise ValueError(f"conflicting object identity for {key}")
            for entry in comp["mirrors"]:
                mid, url = entry["mirror_id"], entry["url"]
                if mid == "cn-oss" and url != https(route["base_url"].rstrip("/") + "/" + key):
                    raise ValueError(f"incorrect cn-oss URL for {key}")
                if prior["mirrors"].setdefault(mid, url) != url:
                    raise ValueError(f"conflicting {mid} URLs for {key}")

    files = snapshots.copy()
    compat = site / "v1/compat/nightly-releases.json"
    if compat.is_file():
        if not isinstance(load(compat), list):
            raise ValueError("invalid nightly compatibility list")
        files.append(compat)
    files.extend(channels)
    files.append(site / "v1/mirrors.json")

    binary, checksum = (site / key for key in BOOTSTRAP_KEYS)
    bootstrap = []
    if binary.exists() or checksum.exists():
        if not binary.is_file() or not checksum.is_file():
            raise ValueError("incomplete bootstrap pair")
        if not valid_bootstrap(file_identity(binary), binary.name, checksum):
            raise ValueError("invalid bootstrap binary or checksum")
        bootstrap = [binary, checksum]
    return components, files, bootstrap


def backfill_source(key, comp, config):
    sources = []
    for mid, url in comp["mirrors"].items():
        mirror = config["mirrors"].get(mid)
        if mid == "cn-oss" or not mirror or not mirror["enabled"]:
            continue
        expected = https(mirror["base_url"].rstrip("/") + "/" + object_key(mirror, comp))
        if url != expected:
            raise ValueError(f"incorrect {mid} URL for {key}")
        sources.append((mid != "global-github", mid, url))
    if not sources:
        raise ValueError(f"no enabled source mirror to backfill {key}")
    return min(sources)[2]


def preflight_files(site, files, bootstrap):
    # Keep the manifest order for publication. Existing bootstrap bytes may be newer.
    existing, missing = {}, {}
    for path in files:
        key = path.relative_to(site).as_posix()
        expected = file_identity(path)
        if exists("cn-oss", key):
            check_origin(key, expected)
            existing[path] = (key, expected)
        else:
            missing[path] = (key, expected)

    local_keys = {path.relative_to(site).as_posix() for path in files}
    for key in MUTABLE_CONTROL_KEYS:
        if key not in local_keys and exists("cn-oss", key):
            raise ValueError(f"missing version ledger for {key}")

    bin_key, sha_key = BOOTSTRAP_KEYS
    binary, checksum = site / bin_key, site / sha_key
    bin_exists = exists("cn-oss", bin_key)
    sha_exists = exists("cn-oss", sha_key)
    if bin_exists != sha_exists:
        raise ValueError("incomplete bootstrap pair on cn-oss; rerun publish-ecosup.yml")
    if bin_exists:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_sha = Path(tmp) / checksum.name
            bin_info = fetch_origin("cn-oss", bin_key, Path(tmp) / binary.name)
            sha_info = fetch_origin("cn-oss", sha_key, tmp_sha)
            if not valid_bootstrap(bin_info, binary.name, tmp_sha):
                raise ValueError("inconsistent bootstrap pair on cn-oss; rerun publish-ecosup.yml")
            existing[binary] = (bin_key, bin_info)
            existing[checksum] = (sha_key, sha_info)
    elif bootstrap:
        missing[binary] = (bin_key, file_identity(binary))
        missing[checksum] = (sha_key, file_identity(checksum))
    return existing, missing


def sync_r2(site, root, work, config, *, apply=False):
    if "cn-oss" not in routes(config):
        raise ValueError("inactive cn-oss route")
    route = config["mirrors"]["cn-oss"]
    base = route["base_url"].rstrip("/")
    components, files, bootstrap = backfill_manifest(site, root, route)
    existing_files, missing_files = preflight_files(site, files, bootstrap)
    existing_objects, missing_objects = [], []
    for key, comp in sorted(components.items()):
        if exists("cn-oss", key):
            existing_objects.append((key, comp))
        else:
            missing_objects.append((key, comp, backfill_source(key, comp, config)))

    summary = dict(
        dry_run=not apply,
        objects_uploaded=0,
        objects_skipped=len(existing_objects),
        objects_missing=len(missing_objects) if not apply else 0,
        files_uploaded=0,
        files_skipped=len(existing_files),
        files_missing=len(missing_files) if not apply else 0,
    )
    if not apply:
        return summary

    # An earlier upload may have succeeded without ever passing public readback.
    for key, comp in existing_objects:
        readback(f"{base}/{key}", comp)
    for key, comp, src_url in missing_objects:
        tmp_file = work / f"backfill-{comp['archive_sha256']}-{comp['archive_name']}"
        try:
            fetch(src_url, comp, tmp_file)
            transfer("cn-oss-create", key, tmp_file)
        finally:
            tmp_file.unlink(missing_ok=True)
        readback(f"{base}/{key}", comp)
        summary["objects_uploaded"] += 1

    # Signed metadata may have expired during object transfers.
    verify(load(site / "v1/mirrors.json"), root, "mirrors", "mirrors")
    for path in files:
        if path.parent.name == "channels":
            read_channel(site, path.stem, root)

    # Publish dependencies before pointers and check each public URL before proceeding.
    for path in files:
        if path in existing_files:
            key, expected = existing_files[path]
        else:
            key, expected = missing_files[path]
            transfer("cn-oss-create", key, path)
            summary["files_uploaded"] += 1
        readback(f"{base}/{key}", expected, fetcher=fetch)

    # Finish the pair before a public readback failure can interrupt publication.
    bootstrap_paths = [
        site / key
        for key in BOOTSTRAP_KEYS
        if site / key in existing_files or site / key in missing_files
    ]
    for path in bootstrap_paths:
        if path in missing_files:
            key, _ = missing_files[path]
            transfer("cn-oss-create", key, path)
            summary["files_uploaded"] += 1
    for path in bootstrap_paths:
        key, expected = existing_files.get(path) or missing_files[path]
        readback(f"{base}/{key}", expected, fetcher=fetch)
    return summary


def promote(site, files, config):
    base = config["mirrors"]["cn-oss"]["base_url"].rstrip("/")
    for path in files:
        key = path.relative_to(site).as_posix()
        with path.open("rb") as src:
            expected = hash_stream(src)
        url = f"{base}/{key}"
        print(f"Promoting {key} on cn-oss", file=sys.stderr, flush=True)
        transfer("cn-oss", key, path)
        readback(url, expected, fetcher=fetch)


def publish(
    channel,
    site,
    root,
    key,
    assets,
    work,
    config,
    report,
    *,
    slim_yosys=None,
    build_slim_yosys=False,
):
    old, prev = previous(site, channel, root)
    registry = load(assets / "registry.json")
    plan = load(assets / "release.json") if channel == "nightly" else alpha_plan(registry)
    if channel == "alpha" and any(item["tag"] == plan["tag"] for item in old.get("history", [])):
        raise ValueError("release tag already bound")
    if channel == "alpha" and old and plan["tag"] == old["latest"]["tag"]:
        if (
            prev["provenance"]["registry_sha256"] != digest(registry)
            or plan["tools"]["ecc"]["commit"] != prev["compatibility"]["ecc_commit"]
        ):
            raise ValueError("release tag already bound to different inputs")
        if slim_yosys or build_slim_yosys:
            if "yosys" not in prev["provenance"]:
                raise ValueError("release tag already bound to full OSS CAD Suite")
            prior = prev["components"]["yosys"]
            _, entry = prepare_slim(
                suite_lock(plan["oss"]),
                plan["oss"]["date"],
                work,
                config,
                prior["license"],
                slim_yosys,
                build_slim_yosys,
            )
            if any(prior[k] != entry[k] for k in ("archive_sha256", "archive_name")):
                raise ValueError("release tag already bound to different Yosys")
        snap = None
    else:
        snap = compose(
            channel,
            registry,
            plan,
            prev,
            assets,
            work,
            config,
            load(assets / "licenses.json"),
            slim_yosys=slim_yosys,
            build_slim_yosys=build_slim_yosys,
        )
    if snap is None:
        print("No component changes. Skipping dated release.")
        if datetime.fromisoformat(old["expires_at"]) - now() < timedelta(days=7):
            return point(site, prev, old, root, key, renew=True)
        return []
    candidate = work / "candidate"
    point(candidate, snap, old, root, key, candidate=True)
    shutil.copyfile(site / "v1/mirrors.json", candidate / "v1/mirrors.json")
    report.mkdir()
    combination(candidate, snap, report)
    snap["provenance"].update(
        verified_gcd_e2e=True, gate_report_sha256=digest(load(report / "result.json"))
    )
    compliance(report, snap)
    files = point(site, snap, old, root, key)
    shutil.copyfile(files[0], report / "snapshot.json")
    return files


def dated_release(assets, report):
    snap = load(report / "manifest.json")
    tag = snap["release_tag"]
    body = compatibility_release(snap)["body"] + f"Snapshot: {digest(snap)}"
    files = [
        str(report / name)
        for name in ("snapshot.json", "manifest.json", "provenance.json", "THIRD_PARTY_NOTICES")
    ]
    files.extend(str(p) for p in sorted(assets.glob("*-nightly-linux-x86_64.tar.gz*")))
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            os.environ["GITHUB_REPOSITORY"],
            "--target",
            os.environ["GITHUB_SHA"],
            "--prerelease",
            "--title",
            tag,
            "--notes",
            body,
            *files,
        ],
        check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=[
            "alpha",
            "nightly",
            "mirrors",
            "prior",
            "prune",
            "suite",
            "renew-alpha",
            "sync-r2",
        ],
    )
    parser.add_argument("--site", type=Path, default=Path("site"))
    parser.add_argument("--assets", type=Path, default=Path("assets"))
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--private", type=Path)
    parser.add_argument("--key-id")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--quota-gib", type=int, default=100, choices=range(1, 101), metavar="1..100"
    )
    parser.add_argument("--date")
    parser.add_argument("--sha256")
    yosys = parser.add_mutually_exclusive_group()
    yosys.add_argument(
        "--slim-yosys",
        type=Path,
        metavar="ARCHIVE",
        help="verified gzip archive alongside the trusted builder's provenance.json",
    )
    yosys.add_argument(
        "--build-slim-yosys",
        nargs="?",
        type=Path,
        const=True,
        metavar="SOURCE",
        help="build and verify from a local OSS CAD archive or fetch the locked archive",
    )
    args = parser.parse_args()
    if (args.slim_yosys or args.build_slim_yosys) and args.mode not in ("alpha", "nightly"):
        parser.error("slim Yosys requires alpha or nightly")
    if args.mode in ("alpha", "nightly", "suite") and not args.apply:
        parser.error("object uploads require --apply")
    site = args.site
    root = load(args.trust_root)
    key = (args.key_id, args.private)
    if args.mode == "suite" and not (args.date and args.sha256):
        parser.error("suite requires --date and --sha256")
    if args.mode not in ("prior", "suite", "prune", "sync-r2") and not (
        args.key_id and args.private
    ):
        parser.error("signing requires --private and --key-id")
    if args.mode == "prior":
        write(args.assets, previous(site, "nightly", root)[1])
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if args.mode == "mirrors":
            config = load(MIRRORS)
            if args.apply:
                check_control_copy(site, config, "mirrors")
            files = sign_routes(site, root, key, config)
        else:
            config = verify(load(site / "v1/mirrors.json"), root, "mirrors", "mirrors")
            if args.mode == "sync-r2":
                print(
                    json.dumps(sync_r2(site, root, work, config, apply=args.apply), sort_keys=True)
                )
                return
            if args.mode == "prune":
                snaps = [
                    verified_snapshot(path, root) for path in (site / "v1/snapshots").glob("*.json")
                ]
                print(
                    prune(
                        sorted(snaps, key=lambda s: s["published_at"], reverse=True),
                        config,
                        quota=args.quota_gib * 1024**3,
                        apply=args.apply,
                    )
                )
                return
            if args.mode == "suite":
                lock = suite_lock({"date": args.date, "sha256": args.sha256})
                src = work / lock["url"].split("/")[-1]
                identity = fetch(lock["url"], {"archive_sha256": args.sha256}, src)
                print(freeze(dict(archive_name=src.name, **identity), config, src))
                return
            if args.apply:
                check_control_copy(site, config, args.mode.removeprefix("renew-"))
            if args.mode == "renew-alpha":
                old, prev = read_channel(site, "alpha", root, allow_expired=True)
                files = point(site, prev, old, root, key, renew=True)
            else:
                report = Path("compliance")
                files = publish(
                    args.mode,
                    site,
                    root,
                    key,
                    args.assets,
                    work,
                    config,
                    report,
                    slim_yosys=args.slim_yosys,
                    build_slim_yosys=args.build_slim_yosys,
                )
                if args.mode == "nightly" and files and files[0].parent.name == "snapshots":
                    dated_release(args.assets, report)
        if args.apply:
            promote(site, files, config)


if __name__ == "__main__":
    main()
