"""Resolve OSS CAD Suite from the selected ECC ref at package-generation time."""

import argparse
import base64
import datetime
import json
import re
import subprocess
import tomllib
from pathlib import Path


def resolve(repo, ref):
    # These supported stable tags predate ECC's revision.toml.
    if repo == "openecos-projects/ecc" and ref in {"v0.1.0-alpha.11", "v0.1.0-alpha.12"}:
        lock = tomllib.loads(Path(__file__).with_name("legacy-oss.toml").read_text())[
            "oss_cad_suite"
        ]
        return lock["version"], lock["sha256"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(
        r"(?:[0-9a-f]{40}|v[0-9][0-9A-Za-z.+-]*)", ref
    ):
        raise ValueError("expected a GitHub repository and an exact ECC tag or commit")
    url = f"https://raw.githubusercontent.com/{repo}/{ref}/.github/revision.toml"
    manifest = subprocess.check_output(
        ["curl", "-fsSL", "--connect-timeout", "10", "--max-time", "30", "--retry", "2", url],
        text=True,
    )
    lock = tomllib.loads(manifest)["oss_cad_suite"]
    date, sha = lock["version"], lock["sha256"]
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date) or not re.fullmatch(
        r"[0-9a-f]{64}", sha
    ):
        raise ValueError(f"invalid OSS CAD Suite lock in {repo}@{ref}")
    datetime.date.fromisoformat(date)
    return date, sha


def sync(rules_file, lock_file, *, verify_only=False):
    rules = tomllib.loads(rules_file.read_text())
    data = json.loads(lock_file.read_text())
    version, sha = resolve(rules["ecc"]["src"]["github"], data["ecc"]["version"])
    url = rules["oss_cad_suite"]["url_template"].format(
        version=version, registry=version.replace("-", "")
    )
    entry = data["oss_cad_suite"]
    sri = "sha256-" + base64.b64encode(bytes.fromhex(sha)).decode()
    if (entry["version"], entry["sha256_hex"], entry["src"]["url"], entry["src"]["sha256"]) == (
        version,
        sha,
        url,
        sri,
    ):
        return
    if verify_only:
        raise ValueError(
            f"installer OSS CAD Suite differs from ECC {data['ecc']['version']}: expected {version} ({sha})"
        )
    # The ECC digest is an input to the fetch, including on Nix store hits.
    output = subprocess.check_output(["nix-prefetch-url", "--print-path", url, sha], text=True)
    archive = Path(output.splitlines()[-1])
    entry.update(version=version, sha256_hex=sha, size=archive.stat().st_size)
    entry["src"].update(url=url, sha256=sri)
    lock_file.write_text(json.dumps(data, sort_keys=True, indent=4, ensure_ascii=False))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    lock = modes.add_parser("resolve")
    lock.add_argument("repo")
    lock.add_argument("ref")
    for mode in ("sync", "verify"):
        update = modes.add_parser(mode)
        update.add_argument("rules", type=Path)
        update.add_argument("locks", type=Path)
    args = cli.parse_args()
    if args.mode == "resolve":
        print(*resolve(args.repo, args.ref))
    else:
        sync(args.rules, args.locks, verify_only=args.mode == "verify")
