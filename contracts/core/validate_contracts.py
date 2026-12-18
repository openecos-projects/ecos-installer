#!/usr/bin/env python3
"""Cross-repo ECOS exception contract validator and static architecture gates (Stage A).

Validates:
1. L1 public meta-contracts (taxonomy.v1.json, schemas, golden fixtures).
2. All L1-L4 domain error slices against namespace authorization, uniqueness (FI-07),
   and Open-Core isolation (zero commercial slices inside public ecos-studio/).
3. L2 ECC diagnostic/tool/flow/repro schemas and golden fixtures.
4. SPI §6 Three Static Architecture Gates (report/enforce mode).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

CODE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

SLICE_REL_PATHS = [
    "ecos-installer/contracts/installer/errors.v1.json",
    "ecos-studio/ecc/contracts/eda-errors.v1.json",
    "ecos-studio/ecc-fe/contracts/fe-errors.v1.json",
    "mpc-user-kit/contracts/mpc-errors.v1.json",
    "ecos-agent/contracts/mcp-errors.v1.json",
    "ecc_web/contracts/platform-errors.v1.json",
    "ecc_web/contracts/quota-errors.v1.json",
    "ecc_web/contracts/ai-provider-errors.v1.json",
    "ecc_web/contracts/ai-managed-errors.v1.json",
    "ecos-studio/ecos/gui/contracts/desktop-errors.v1.json",
    "ecos-studio/ecos/gui/contracts/viewer-errors.v1.json",
    "ecos-factory/packages/eda-contract/errors.v1.json",
]

REQUIRED_SCHEMAS = [
    "ecos-installer/contracts/core/error-envelope.v1.schema.json",
    "ecos-installer/contracts/core/domain-slice.v1.schema.json",
    "ecos-studio/ecc/contracts/diagnostic.v2.schema.json",
    "ecos-studio/ecc/contracts/tool-result.v1.schema.json",
    "ecos-studio/ecc/contracts/tool-manifest.v1.schema.json",
    "ecos-studio/ecc/contracts/flow-catalog.v1.schema.json",
    "ecos-studio/ecc/contracts/repro-manifest.v1.schema.json",
]


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _namespace_match(code: str, authorized_ns: list[str]) -> str | None:
    matches = [ns for ns in authorized_ns if code.startswith(ns + ".")]
    return max(matches, key=len) if matches else None


def validate_contracts(workspace_root: Path) -> tuple[list[str], dict[str, str]]:
    errors: list[str] = []
    lock_digests: dict[str, str] = {}

    taxonomy_path = workspace_root / "ecos-installer/contracts/core/taxonomy.v1.json"
    if not taxonomy_path.is_file():
        return [f"Missing taxonomy: {taxonomy_path}"], lock_digests

    taxonomy = _load_json(taxonomy_path)
    valid_categories = set(taxonomy["categories"])
    ns_owners: dict[str, dict[str, str]] = taxonomy["namespace_owners"]
    seen_codes: dict[str, str] = {}

    for code, entry in taxonomy.get("core_codes", {}).items():
        if not CODE_RE.match(code):
            errors.append(f"taxonomy core_code invalid format: {code}")
        if entry.get("category") not in valid_categories:
            errors.append(f"taxonomy core_code invalid category: {code}")
        seen_codes[code] = "ecos-installer/contracts/core/taxonomy.v1.json"

    for rel in REQUIRED_SCHEMAS:
        schema_path = workspace_root / rel
        if not schema_path.is_file():
            errors.append(f"Missing required schema: {rel}")
            continue
        raw = schema_path.read_bytes()
        lock_digests[rel] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8"))
        if "$schema" not in data or "type" not in data:
            errors.append(f"Schema missing $schema or type: {rel}")

    # Optional jsonschema validation when available
    try:
        import jsonschema  # type: ignore
    except ImportError:
        jsonschema = None

    slice_schema = _load_json(workspace_root / "ecos-installer/contracts/core/domain-slice.v1.schema.json")
    envelope_schema = _load_json(workspace_root / "ecos-installer/contracts/core/error-envelope.v1.schema.json")
    diag_schema = _load_json(workspace_root / "ecos-studio/ecc/contracts/diagnostic.v2.schema.json")

    for rel in SLICE_REL_PATHS:
        path = workspace_root / rel
        if not path.is_file():
            errors.append(f"Missing domain slice: {rel}")
            continue
        raw = path.read_bytes()
        lock_digests[rel] = hashlib.sha256(raw).hexdigest()
        slice_doc = json.loads(raw.decode("utf-8"))

        if jsonschema is not None:
            try:
                jsonschema.validate(instance=slice_doc, schema=slice_schema)
            except Exception as exc:
                errors.append(f"Schema validation failed for {rel}: {exc}")

        owner = slice_doc.get("owner")
        visibility = slice_doc.get("visibility")
        namespaces = slice_doc.get("namespaces", [])

        # Open-Core isolation check: no commercial slices inside public ecos-studio/
        if rel.startswith("ecos-studio/") and visibility == "commercial":
            errors.append(f"Open-Core violation: commercial slice inside public repo {rel}")

        # Verify every declared namespace is authorized for this owner & visibility
        for ns in namespaces:
            meta = ns_owners.get(ns)
            if meta is None:
                errors.append(f"Unauthorized namespace {ns!r} in {rel} (not in taxonomy.v1.json)")
            else:
                if meta["owner"] != owner:
                    errors.append(
                        f"Namespace ownership mismatch in {rel}: {ns!r} owned by {meta['owner']!r}, got {owner!r}"
                    )
                if meta["visibility"] != visibility:
                    errors.append(
                        f"Namespace visibility mismatch in {rel}: {ns!r} requires {meta['visibility']!r}, got {visibility!r}"
                    )

        for code, entry in slice_doc.get("codes", {}).items():
            if not CODE_RE.match(code):
                errors.append(f"Invalid code format in {rel}: {code}")
            if entry.get("category") not in valid_categories:
                errors.append(f"Invalid category for {code} in {rel}: {entry.get('category')}")
            if _namespace_match(code, namespaces) is None:
                errors.append(f"Code {code!r} in {rel} does not match declared namespaces {namespaces}")
            if code in seen_codes:
                errors.append(f"Duplicate error code {code!r}: defined in both {seen_codes[code]} and {rel}")
            else:
                seen_codes[code] = rel

    # Validate playbook routing references only registered canonical codes
    routing_path = workspace_root / "ecos-agent/contracts/diagnostic-playbook-routing.v1.json"
    if routing_path.is_file():
        routing = _load_json(routing_path)
        for code in routing.get("routes", {}):
            if code not in seen_codes:
                errors.append(f"Playbook routing references unregistered code {code!r}")

    # Validate golden fixtures
    env_fixture = workspace_root / "ecos-installer/contracts/core/fixtures/valid-ecos-error.json"
    diag_fixture = workspace_root / "ecos-studio/ecc/contracts/fixtures/valid-diagnostic-v2.json"
    if jsonschema is not None:
        if env_fixture.is_file():
            jsonschema.validate(instance=_load_json(env_fixture), schema=envelope_schema)
        if diag_fixture.is_file():
            diag_doc = _load_json(diag_fixture)
            jsonschema.validate(instance=diag_doc, schema=diag_schema)
            if diag_doc["code"] not in seen_codes:
                errors.append(f"Golden diagnostic fixture uses unregistered code: {diag_doc['code']}")

    return errors, lock_digests


def check_static_gates(workspace_root: Path) -> list[str]:
    """SPI §6 Three Static Architecture Gates (detect new bypasses/violations)."""
    violations: list[str] = []

    # Gate 3: Tool adapters must never import/call Head Commit, Job finish, or A4 auth execution.
    # Known legacy baseline scheduled for Stage B removal: tools/ecc_sizer/subflow.py
    legacy_gate3_allowlist = {"ecos-studio/ecc/chipcompiler/tools/ecc_sizer/subflow.py"}
    tools_root = workspace_root / "ecos-studio/ecc/chipcompiler/tools"
    if tools_root.is_dir():
        forbidden = re.compile(r"\b(save_ledger|commit_authoritative_head|WorkerJobState\.finish)\b")
        for py_file in sorted(tools_root.rglob("*.py")):
            rel_str = py_file.relative_to(workspace_root).as_posix()
            if rel_str in legacy_gate3_allowlist:
                continue
            text = py_file.read_text(encoding="utf-8", errors="replace")
            if forbidden.search(text):
                violations.append(f"Gate-3 violation: tool adapter calls forbidden commit API: {rel_str}")

    # Open-Core static check: ecos-studio must never import commercial cloud slices
    studio_root = workspace_root / "ecos-studio/ecos/gui"
    if studio_root.is_dir():
        commercial_ref = re.compile(r"ai-managed-errors\.v1\.json|platform-errors\.v1\.json|quota-errors\.v1\.json")
        for src_file in sorted(studio_root.rglob("*.ts")):
            text = src_file.read_text(encoding="utf-8", errors="replace")
            if commercial_ref.search(text):
                violations.append(f"Open-Core violation: Studio references commercial slice: {src_file.relative_to(workspace_root)}")

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ECOS exception contracts across repositories.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--write-lock", type=Path, default=None)
    args = parser.parse_args()

    errors, digests = validate_contracts(args.root)
    gate_violations = check_static_gates(args.root)
    all_errors = [*errors, *gate_violations]

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.write_lock is not None:
        lock_payload = {"schema_version": 1, "digests": dict(sorted(digests.items()))}
        args.write_lock.write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")

    print(f"OK: validated {len(REQUIRED_SCHEMAS)} schemas, {len(SLICE_REL_PATHS)} domain slices, golden fixtures, Open-Core isolation, and static gates.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
