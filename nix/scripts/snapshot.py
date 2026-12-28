"""Resolve locked registry assets and CI builds to complete v1 snapshots."""

import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from email.parser import BytesHeaderParser
from pathlib import Path
from urllib.error import HTTPError

import pdk
from envelope import digest, load, now, stamp
from objects import check, exists, fetch, freeze, hash_stream, relative, tree_info

SLIM_TOOLS = Path(__file__).resolve().parents[2] / "tools/slim-yosys"
BACKEND = ["ecc", "yosys", "ecc-placeopt", "kepler-formal"]
AGENT = ["ecos-agent"]
FRONTEND = [
    "ecc-fe",
    "ecc-fe-cpu-rtl",
    "ecc-fe-soc-ysyx-am",
    "ecc-fe-difftest-ref",
    "ecc-fe-examples",
    "slang",
    "verilator",
    "riscv-toolchain",
    "surfer",
]
PATTERNS = {
    "ecc": "ecc-cli-linux-x86_64.tar.gz",
    "ecc-placeopt": "ecc-placeopt-*-linux-x86_64-*.tar.gz",
    "ecc-sizer": "ecc-sizer-*-linux-x64.tar.gz",
    "kepler-formal": "kepler-formal-*-linux-x86_64.tar.gz",
    "ecos-studio": "*.AppImage",
}


def alpha_plan(registry):
    tools = {t["name"]: t for t in registry["tools"]}
    version = tools["ecc"]["versions"][0]["version"]
    tag = "v" + version
    refs = subprocess.check_output(
        [
            "git",
            "ls-remote",
            "--tags",
            tools["ecc"]["homepage"] + ".git",
            f"refs/tags/{tag}",
            f"refs/tags/{tag}^{{}}",
        ],
        text=True,
    )
    commit = refs.strip().splitlines()[-1].split()[0]
    oss = tools["yosys"]["versions"][0]
    date = oss["version"]
    return {
        "tag": tag,
        "tools": {"ecc": {"commit": commit, "version": version}},
        "oss": {
            "date": f"{date[:4]}-{date[4:6]}-{date[6:]}",
            "sha256": oss["platforms"]["linux-x86_64"]["sha256"],
        },
    }


def suite_lock(oss):
    date = oss["date"]
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", date) or not re.fullmatch(
        "[0-9a-f]{64}", oss["sha256"]
    ):
        raise ValueError("invalid suite lock")
    name = "oss-cad-suite-linux-x64-" + date.replace("-", "") + ".tgz"
    return {
        "url": f"https://github.com/YosysHQ/oss-cad-suite-build/releases/download/{date}/{name}",
        "sha256": oss["sha256"],
        "strip_prefix": "oss-cad-suite",
    }


def fetch_locked(lock, expected, path, config):
    # The mutable upstream "-latest" may have moved since nvfetcher ran.
    # Prefer frozen bytes (including the pre-v1 frontend pool) and fail
    # closed on any digest mismatch.
    if "latest" in path.name:
        base = config["mirrors"]["cn-oss"]["base_url"].rstrip("/")
        key = f"{lock['sha256']}/{path.name}"
        v1_key = f"v1/objects/sha256/{key}"
        if exists("cn-oss", v1_key):
            return fetch(f"{base}/{v1_key}", expected, path)
        try:
            return fetch(f"{base}/tools/assets/{key}", expected, path)
        except HTTPError as exc:
            if exc.code != 404:
                raise
    return fetch(lock["url"], expected, path)


def fetch_component(lock, work, config):
    path = work / lock["url"].split("/")[-1]
    expected = {"archive_sha256": lock["sha256"]}
    if "size" in lock:
        expected["size"] = lock["size"]
    fetch_locked(lock, expected, path, config)
    return path


def ecc_runtime_version(path, prefix="", fallback=None):
    """Read the version reported by importlib.metadata.version("ecc") without running ECC."""
    found = []
    with tarfile.open(path, "r|*") as tar:
        for member in tar:
            name = relative(member.name, prefix)
            if not re.fullmatch(r"(?:ecc/)?_internal/[^/]+\.dist-info/METADATA", name):
                continue
            if not member.isfile():
                raise ValueError(f"non-regular distribution metadata: {name}")
            if member.size > 1024 * 1024:
                raise ValueError(f"oversized distribution metadata: {name}")
            with tar.extractfile(member) as stream:
                headers = BytesHeaderParser().parsebytes(stream.read())
            if re.sub(r"[-_.]+", "-", headers.get("Name", "").strip()).lower() != "ecc":
                continue
            versions = headers.get_all("Version", [])
            if len(versions) != 1:
                raise ValueError(f"expected one ECC Version header in {name}")
            version = versions[0]
            if not version.strip() or "\r" in version or "\n" in version:
                raise ValueError(f"invalid ECC Version header in {name}")
            found.append(version.strip())
    if len(found) > 1:
        raise ValueError("ambiguous ECC dist-info metadata")
    if found:
        return found[0]
    if fallback is not None:
        return fallback
    raise ValueError("missing ECC runtime version metadata")


def nightly_file(assets, cid, work):
    (path,) = assets.glob(PATTERNS[cid])
    with path.open("rb") as f:
        check(
            hash_stream(f), {"archive_sha256": Path(str(path) + ".sha256").read_text().split()[0]}
        )
    if cid == "ecos-studio":
        archive = work / (path.name + ".tar.gz")
        with pdk.pack(archive) as tar, path.open("rb") as f:
            info = tarfile.TarInfo(path.name)
            info.size = path.stat().st_size
            info.mode = 0o755
            tar.addfile(info, f)
        return archive, ""
    if cid == "ecc":
        return path, ""
    with tarfile.open(path) as tar:
        prefix = next(iter(tar)).name.removeprefix("./").split("/")[0]
    return path, prefix


def component(path, prefix, version, commit, readonly, license_id, *, slim_receipt=None):
    with path.open("rb") as src:
        if slim_receipt is not None and not src.peek(2).startswith(b"\x1f\x8b"):
            raise ValueError("expected gzip slim Yosys archive")
        identity = hash_stream(src)
    if slim_receipt is not None and any(slim_receipt.get(k) != v for k, v in identity.items()):
        raise ValueError("slim Yosys archive identity mismatch")
    tree, unpacked = tree_info(path, prefix, readonly)
    entry = dict(
        **identity,
        version=version,
        kind="pdk" if readonly else "runtime",
        read_only_data=readonly,
        archive_name=path.name,
        strip_prefix=prefix,
        tree_sha256=tree,
        license=license_id,
    )
    if slim_receipt is not None:
        if any(
            slim_receipt.get(k) != entry[k]
            for k in ("tree_sha256", "strip_prefix", "read_only_data")
        ):
            raise ValueError("slim Yosys tree mismatch")
        entry["unpacked_size"] = unpacked
    if commit:
        entry["commit"] = commit
    return entry


def prepare_slim(lock, version, work, config, license_id, archive, build):
    stage = Path(tempfile.mkdtemp(dir=work))
    if build:
        if archive:
            raise ValueError("choose either a prebuilt slim archive or a source archive")
        source = fetch_component(lock, stage, config) if build is True else Path(build)
        out = stage / "build"
        subprocess.run(
            [
                sys.executable,
                SLIM_TOOLS / "build_slim_yosys.py",
                source,
                out,
                "--sha256",
                lock["sha256"],
            ],
            check=True,
        )
        path = out / "slim-yosys.tar.gz"
        receipt = load(out / "provenance.json")
    else:
        # Verify and freeze the same private copy, even if the caller replaces the input.
        archive = Path(archive)
        if not archive.name.endswith((".tar.gz", ".tgz")):
            raise ValueError("expected gzip slim Yosys archive")
        receipt = load(archive.with_name("provenance.json"))
        path = stage / archive.name
        shutil.copyfile(archive, path)

    if receipt.get("source_archive_sha256") != lock["sha256"]:
        raise ValueError("slim Yosys source does not match suite lock")
    if not isinstance(receipt.get("component"), dict):
        raise ValueError("missing slim Yosys component")
    entry = component(path, "", version, None, False, license_id, slim_receipt=receipt["component"])
    subprocess.run([sys.executable, SLIM_TOOLS / "verify_slim_yosys.py", path], check=True)
    return path, entry


def compose(
    channel,
    registry,
    plan,
    previous,
    assets,
    work,
    config,
    licenses,
    *,
    slim_yosys=None,
    build_slim_yosys=False,
):
    nightly = channel == "nightly"
    tag = plan["tag"]
    pattern = (
        r"v\d+\.\d+\.\d+-nightly\.\d{8}(?:\.[1-9]\d*)?" if nightly else r"v\d+\.\d+\.\d+-alpha\.\d+"
    )
    if not re.fullmatch(pattern, tag):
        raise ValueError("wrong tag for channel")
    tools = plan["tools"]
    commit = registry["pdks"][0]["versions"][0]["version"]
    if nightly and tools["pdk"]["commit"] != commit:
        raise ValueError("PDK commit differs from pinned registry")
    for sha in [commit] + [t["commit"] for t in tools.values()]:
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("expected exact commit")
    if not nightly and tag != "v" + tools["ecc"]["version"]:
        raise ValueError("alpha version differs from tag")
    if licenses["kepler-formal"] != "Apache-2.0" or not all(licenses.values()):
        raise ValueError("missing audited license")
    old = previous.get("components", {})
    components = {}

    def emit(cid, path, prefix, version, sha):
        data = cid.startswith("pdk_pkg:")
        components[cid] = component(
            path, prefix, version, sha, data, licenses["pdk" if data else cid]
        )
        sources[cid] = path

    sources = {}
    yosys_source = None
    versions = {t["name"]: t["versions"][0] for t in registry["tools"]}
    # Alpha may still pin a historical ECC. Nightlies select the engine from
    # their own build plan, independently of the alpha registry.
    requires = versions["ecc"].get("requires", [])
    legacy = (
        "ecc-sizer" in tools and "ecc-placeopt" not in tools
        if nightly
        else "tool:ecc-sizer" in requires and "tool:ecc-placeopt" not in requires
    )
    backend = ["ecc-sizer" if legacy and cid == "ecc-placeopt" else cid for cid in BACKEND]
    for cid in backend:
        if not licenses.get(cid):
            raise ValueError(f"missing audited license for {cid}")
    for cid in backend + FRONTEND + AGENT + (["ecos-studio"] if nightly else []):
        if nightly and cid in PATTERNS:
            info = tools[cid]
            if info["fresh"]:
                path, prefix = nightly_file(assets, cid, work)
                version = info["version"]
                if cid == "ecc":
                    runtime = assets / "ecc.runtime-version"
                    version = (
                        runtime.read_text().strip()
                        if runtime.is_file()
                        else ecc_runtime_version(path, prefix, version)
                    )
                emit(cid, path, prefix, version, info["commit"])
            else:
                if (
                    old[cid]["commit"] != info["commit"]
                    or previous["provenance"]["tools"][cid]["version"] != info["version"]
                ):
                    raise ValueError(f"stale carry for {cid}")
                components[cid] = old[cid].copy()
            continue
        version = versions[cid]["version"]
        lock = versions[cid]["platforms"]["linux-x86_64"]
        if cid == "yosys":
            version = plan["oss"]["date"]
            selected = suite_lock(plan["oss"])
            if selected["sha256"] != lock["sha256"]:
                lock = selected
            if slim_yosys or build_slim_yosys:
                sources[cid], components[cid] = prepare_slim(
                    lock, version, work, config, licenses[cid], slim_yosys, build_slim_yosys
                )
                yosys_source = {
                    "source_archive_sha256": lock["sha256"],
                    "source_url": lock["url"],
                    "source_version": version,
                }
                continue
        prefix = lock.get("strip_prefix", "")
        prior = old.get(cid, {})
        # A legacy ECC entry can match the registry label even when its runtime differs.
        if (
            cid != "ecc"
            and prior.get("archive_sha256") == lock["sha256"]
            and prior["strip_prefix"] == prefix
            and prior["version"] == version
            and prior["size"] == lock.get("size", prior["size"])
        ):
            components[cid] = prior.copy()
            continue
        path = fetch_component(lock, work, config)
        if cid == "ecc":
            version = ecc_runtime_version(path, prefix, version)
        emit(cid, path, prefix, version, tools["ecc"]["commit"] if cid == "ecc" else None)

    profiles = pdk.PROFILES["pdk_profiles"]
    layers = {key for group in profiles.values() for key in group}
    pdk_lock = digest(registry["pdks"][0]["versions"][0])
    if previous.get("provenance", {}).get("pdk_lock_sha256") == pdk_lock and all(
        old.get(cid, {}).get("commit") == commit for cid in layers
    ):
        components.update({cid: old[cid].copy() for cid in layers})
    else:
        pdk.build(registry, work, emit)
    if not layers.issubset(components):
        raise ValueError("incomplete 9T profiles")
    for cid, obj in components.items():
        obj["license"] = licenses["pdk" if cid in layers else cid]
    if (
        nightly
        and previous.get("provenance", {}).get("yosys") == yosys_source
        and components.keys() == old.keys()
        and all(
            all(
                obj.get(k) == old[cid].get(k)
                for k in ("archive_name", "archive_sha256", "strip_prefix", "commit", "license")
            )
            for cid, obj in components.items()
        )
    ):
        return None
    for cid, obj in components.items():
        components[cid] = freeze(obj, config, sources.get(cid))
    ecc = components["ecc"]
    run = assets / "ecc.run"
    provenance = {
        "pdk_commit": commit,
        "pdk_lock_sha256": pdk_lock,
        "oss_cad_date": plan["oss"]["date"],
        "verified_gcd_e2e": False,
        "recipe_tree": plan.get("recipe_tree"),
        "tools": {cid: dict(info) for cid, info in tools.items()},
        "ecc_ci_run_id": run.read_text().strip()
        if run.exists()
        else previous.get("provenance", {}).get("ecc_ci_run_id"),
        "registry_sha256": digest(registry),
    }
    if yosys_source:
        provenance["yosys"] = yosys_source
    default = pdk.PROFILES["default_pdk_profile"]
    return {
        "schema_version": 1,
        "channel": channel,
        "release_tag": tag,
        "published_at": stamp(now()),
        "platform": "linux-x86_64",
        "compatibility": {
            "ecc_version": ecc["version"],
            "ecos_agent_version": components["ecos-agent"]["version"],
            "ecos_agent_contract_major": 1,
            "ecc_commit": ecc["commit"],
            "cli_protocol_version": 2,
            "workspace_schema_version": 3,
            "pdk_schema": "ics55-v2",
            "pdk_supported_profiles": list(profiles),
            "default_pdk_profile": default,
        },
        "suites": {
            "ecc_only": ["ecc"],
            "backend_default": backend + ["pdk:" + default],
            "studio_agent": backend + ["pdk:" + default, "ecc-fe", "slang", "verilator"] + AGENT,
            "frontend_cpu_sim": [
                "ecc-fe-cpu-rtl",
                "ecc-fe-soc-ysyx-am",
                "ecc-fe-difftest-ref",
                "ecc-fe-examples",
                "riscv-toolchain",
            ],
            "frontend": FRONTEND,
        },
        "components": components,
        "pdk_profiles": profiles,
        "provenance": provenance,
    }
