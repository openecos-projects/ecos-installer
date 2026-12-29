"""Reject oversized online objects and incomplete release metadata before signing."""

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent / "pdk-tiering"))
from ecos_archive import LIMIT, archive_meta


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def present(value):
    return isinstance(value, str) and value.strip().upper() not in {
        "",
        "NOASSERTION",
        "NONE",
        "UNKNOWN",
        "TBD",
        "N/A",
    }


def url(value):
    if not present(value) or re.search(r"\s", value):
        return False
    parts = urlsplit(value)
    return parts.scheme == "https" and parts.hostname and parts.path.strip("/")


def inspect_component(component, artifacts):
    if not isinstance(component, dict):
        yield "expected component object"
        return
    offline = component.get("kind") == "offline_bundle"
    mirrors = component.get("mirrors", [])
    if not isinstance(mirrors, list) or not all(isinstance(m, dict) for m in mirrors):
        yield "invalid mirrors"
        mirrors = []
    for index, item in enumerate([component, *mirrors]):
        if index and "size" not in item:
            continue
        size = item.get("size")
        if type(size) is not int or size <= 0 or (not offline and size > LIMIT):
            label = f"mirror[{index - 1}] " if index else ""
            yield f"{label}invalid size {size!r} (online limit {LIMIT})"
    for key in ("archive_sha256", "tree_sha256"):
        if not digest(component.get(key)):
            yield f"missing or invalid {key}"
    license_id = component.get("license")
    if not present(license_id):
        yield "missing license"
    if not present(component.get("third_party_notices", component.get("THIRD_PARTY_NOTICES"))):
        yield "missing THIRD_PARTY_NOTICES reference"
    if not url(component.get("source_url")):
        yield "missing or invalid source_url"
    if isinstance(license_id, str) and re.search(r"(?<![a-z])[al]?gpl", license_id, re.I):
        if not url(component.get("source_archive_url")):
            yield "missing or invalid source_archive_url"
        if not digest(component.get("source_archive_sha256")):
            yield "missing or invalid source_archive_sha256"
    if artifacts is not None:
        name = component.get("archive_name")
        if not isinstance(name, str) or not present(name) or Path(name).name != name:
            yield "invalid archive_name"
            return
        path = artifacts / name
        if path.is_symlink() or not path.is_file():
            yield f"missing archive: {name}"
            return
        for key, actual in archive_meta(path).items():
            if component.get(key) != actual:
                yield f"{name} mismatched {key}"


def check(document, artifacts=None):
    if not isinstance(document, dict):
        raise ValueError("expected snapshot object")
    payload = document.get("payload", document)
    components = payload.get("components") if isinstance(payload, dict) else None
    if not isinstance(components, dict) or not components:
        raise ValueError("missing or empty components")
    return [
        f"{key}: {error}"
        for key, component in components.items()
        for error in inspect_component(component, artifacts)
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument(
        "--artifacts", type=Path, help="also check local archive bytes and 8 MiB chunks"
    )
    args = parser.parse_args()
    try:
        result = check(
            json.loads(args.snapshot.read_bytes(), object_pairs_hook=unique_keys), args.artifacts
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    for error in result:
        print(error, file=sys.stderr)
    return int(bool(result))


if __name__ == "__main__":
    sys.exit(main())
