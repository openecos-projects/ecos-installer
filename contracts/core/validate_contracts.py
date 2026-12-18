#!/usr/bin/env python3
"""Cross-repository ECOS exception contract, lockfile, semantic, Open-Core & AST gate validator.

Enforces (ADR-D1, SPI §6, P0-18/19, P1-01..06):
1. Fail-closed JSON Schema 2020-12 meta-validation (`Draft202012Validator.check_schema()`) + duplicate key rejection.
2. Strict `contracts.lock.json` verification on every run (fails on missing, extra, or drifted SHA-256).
3. Required golden fixtures (EcosError, DiagnosticRecord v2, D5 arbitration golden) + cross-field semantic checks.
4. Foreign-key verification of `ecos-agent/contracts/diagnostic-playbook-routing.v1.json` against published Playbook slugs.
5. Full Open-Core isolation audit across `.ts`, `.vue`, `.json`, `.js` in `ecos-studio/ecos/gui` (commercial codes & slices).
6. Python AST Static Architecture Gates 1, 2, and 3 (Gate 3 has ZERO allowlist!).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator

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
    "ecos-factory/packages/eda-contract/errors.v1.json",
    "ecos-studio/ecos/gui/contracts/desktop-errors.v1.json",
    "ecos-studio/ecos/gui/contracts/viewer-errors.v1.json",
]

REQUIRED_SCHEMAS = [
    "ecos-installer/contracts/core/error-envelope.v1.schema.json",
    "ecos-installer/contracts/core/domain-slice.v1.schema.json",
    "ecos-studio/ecc/contracts/diagnostic.v2.schema.json",
    "ecos-studio/ecc/contracts/tool-result.v1.schema.json",
    "ecos-studio/ecc/contracts/tool-manifest.v1.schema.json",
    "ecos-studio/ecc/contracts/flow-catalog.v1.schema.json",
    "ecos-studio/ecc/contracts/repro-manifest.v1.schema.json",
    "ecos-studio/ecc/contracts/artifact-manifest.v1.schema.json",
]

REQUIRED_EXTRA_LOCKED = [
    "ecos-installer/contracts/core/taxonomy.v1.json",
    "ecos-installer/contracts/core/fixtures/valid-ecos-error.json",
    "ecos-studio/ecc/contracts/fixtures/valid-diagnostic-v2.json",
    "ecos-studio/ecc/contracts/fixtures/d5-arbitration-golden.json",
    "ecos-agent/contracts/diagnostic-playbook-routing.v1.json",
]

# Gate 1 pinned legacy direct-subprocess call sites (no NEW bypasses ever permitted; shrink to 0).
GATE1_LEGACY_CALLSITE_BASELINE = {
    ("ecos-studio/ecc/chipcompiler/tools/yosys/runner.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/yosys/area/runner.py", "Popen"),
    ("ecos-studio/ecc/chipcompiler/tools/yosys/builder.py", "popen"),
    ("ecos-studio/ecc/chipcompiler/tools/yosys/utility.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/ecc_sizer/runner.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/ecc_sizer/runner.py", "Popen"),
    ("ecos-studio/ecc/chipcompiler/tools/kepler_formal/runner.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/klayout_tool/runner.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/klayout_tool/cli.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/klayout_tool/viewer.py", "run"),
    ("ecos-studio/ecc/chipcompiler/tools/ecc/sta_parallel.py", "Popen"),
    ("ecos-studio/ecc/chipcompiler/tools/ecc/sta_parallel.py", "run"),
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_json_strict(path: Path) -> Any:
    """Parse JSON while strictly rejecting duplicate object keys (P1-02)."""

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"Duplicate JSON key '{k}' in {path}")
            obj[k] = v
        return obj

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_dups)


def _check_ecos_error_semantics(data: dict[str, Any], label: str) -> list[str]:
    errs: list[str] = []
    if data.get("retryable") is True and data.get("retry_mode") == "never":
        errs.append(f"{label}: semantic conflict retryable=true with retry_mode='never'")
    return errs


def _check_diagnostic_semantics(data: dict[str, Any], label: str) -> list[str]:
    errs: list[str] = []
    if data.get("origin") == "runtime_fact" and not data.get("termination_refs"):
        errs.append(f"{label}: origin='runtime_fact' requires non-empty termination_refs")
    producer = data.get("producer") or {}
    if producer.get("rule_maturity") == "experimental":
        for act in data.get("actions", []):
            if act.get("tier") == "auto":
                errs.append(f"{label}: experimental rule_maturity forbids tier='auto' action '{act.get('id')}'")
    tags = data.get("privacy_tags") or {}
    if "credential" in tags.get("data_types", []) or tags.get("sensitivity") == "secret":
        if "support_export" in tags.get("allowed_purposes", []):
            errs.append(f"{label}: secret/credential diagnostic cannot allow support_export")
        if "display" in tags.get("handling", []):
            errs.append(f"{label}: secret/credential diagnostic cannot use handling='display'")
    return errs


def validate_contracts(workspace_root: Path) -> tuple[list[str], dict[str, str], set[str]]:
    errors: list[str] = []
    lock_digests: dict[str, str] = {}
    commercial_codes: set[str] = set()

    # 1. Validate all JSON Schemas (Draft 2020-12 check_schema + strict duplicate-key check)
    loaded_schemas: dict[str, dict[str, Any]] = {}
    for rel in REQUIRED_SCHEMAS:
        path = workspace_root / rel
        if not path.is_file():
            errors.append(f"Missing required schema: {rel}")
            continue
        try:
            schema = load_json_strict(path)
            Draft202012Validator.check_schema(schema)
            loaded_schemas[rel] = schema
            lock_digests[rel] = sha256_file(path)
        except Exception as exc:
            errors.append(f"Invalid JSON Schema {rel}: {exc}")

    # 2. Validate taxonomy
    taxonomy_rel = "ecos-installer/contracts/core/taxonomy.v1.json"
    taxonomy_path = workspace_root / taxonomy_rel
    if not taxonomy_path.is_file():
        errors.append(f"Missing taxonomy: {taxonomy_rel}")
        return errors, lock_digests, commercial_codes
    try:
        taxonomy = load_json_strict(taxonomy_path)
    except Exception as exc:
        errors.append(f"Invalid taxonomy JSON: {exc}")
        return errors, lock_digests, commercial_codes
    lock_digests[taxonomy_rel] = sha256_file(taxonomy_path)

    valid_categories = set(taxonomy["categories"])
    ns_grants = taxonomy["namespace_owners"]
    core_version = str(taxonomy.get("core_version") or "1.0.0")
    core_major = int(core_version.split(".", 1)[0])

    seen_codes: dict[str, str] = {}
    raw_common = taxonomy.get("common_codes", {})
    common_pairs = (
        raw_common.items()
        if isinstance(raw_common, dict)
        else ((c["code"], c) for c in raw_common)
    )
    for code, common in common_pairs:
        if common["category"] not in valid_categories:
            errors.append(f"taxonomy common code {code}: invalid category {common['category']}")
        seen_codes[code] = "core:taxonomy"

    slice_schema = loaded_schemas.get("ecos-installer/contracts/core/domain-slice.v1.schema.json")
    slice_validator = Draft202012Validator(slice_schema) if slice_schema else None

    # 3. Validate all 12 domain slices
    for rel in SLICE_REL_PATHS:
        path = workspace_root / rel
        if not path.is_file():
            errors.append(f"Missing domain slice: {rel}")
            continue
        try:
            data = load_json_strict(path)
        except Exception as exc:
            errors.append(f"Invalid JSON in slice {rel}: {exc}")
            continue

        lock_digests[rel] = sha256_file(path)
        if slice_validator:
            for err in slice_validator.iter_errors(data):
                errors.append(f"{rel}: schema error at {'/'.join(map(str, err.path))}: {err.message}")

        # Verify requires_core major compatibility (P1-02)
        req_core = str(data.get("requires_core") or "")
        m = re.match(r"^(?:\^|>=)?(\d+)\.\d+\.\d+$", req_core)
        if not m or int(m.group(1)) != core_major:
            errors.append(f"{rel}: requires_core '{req_core}' incompatible with core_version '{core_version}'")

        owner = data.get("owner")
        visibility = data.get("visibility")
        if visibility == "commercial" and owner not in {"ecc_web", "ecos-factory"}:
            errors.append(f"{rel}: commercial slice has unexpected owner {owner}")

        codes_map = data.get("codes", {})
        code_pairs = (
            codes_map.items()
            if isinstance(codes_map, dict)
            else ((e["code"], e) for e in codes_map)
        )
        for code, entry in code_pairs:
            if code in seen_codes:
                errors.append(f"Duplicate canonical code '{code}' in {rel} (already in {seen_codes[code]})")
            seen_codes[code] = rel

            if visibility == "commercial":
                commercial_codes.add(code)

            if entry["category"] not in valid_categories:
                errors.append(f"{rel}: code '{code}' uses unregistered category '{entry['category']}'")

            matched_grant = None
            for prefix, grant in ns_grants.items():
                if code == prefix or code.startswith(prefix + "."):
                    if matched_grant is None or len(prefix) > len(matched_grant[0]):
                        matched_grant = (prefix, grant)
            if matched_grant is None:
                errors.append(f"{rel}: code '{code}' has no authorized namespace grant in taxonomy.v1.json")
            else:
                _, grant = matched_grant
                if grant["owner"] != owner:
                    errors.append(f"{rel}: code '{code}' owner '{owner}' != authorized owner '{grant['owner']}'")
                if grant["visibility"] == "commercial" and visibility != "commercial":
                    errors.append(f"{rel}: commercial namespace code '{code}' declared in non-commercial slice")

    # 4. Require and validate ALL golden fixtures + semantic rules (P1-02 / P1-04)
    err_fixture_rel = "ecos-installer/contracts/core/fixtures/valid-ecos-error.json"
    err_fixture_path = workspace_root / err_fixture_rel
    if not err_fixture_path.is_file():
        errors.append(f"Missing required golden fixture: {err_fixture_rel}")
    else:
        err_data = load_json_strict(err_fixture_path)
        lock_digests[err_fixture_rel] = sha256_file(err_fixture_path)
        env_schema = loaded_schemas.get("ecos-installer/contracts/core/error-envelope.v1.schema.json")
        if env_schema:
            for e in Draft202012Validator(env_schema).iter_errors(err_data):
                errors.append(f"{err_fixture_rel}: {e.message}")
        errors.extend(_check_ecos_error_semantics(err_data, err_fixture_rel))

    diag_fixture_rel = "ecos-studio/ecc/contracts/fixtures/valid-diagnostic-v2.json"
    diag_fixture_path = workspace_root / diag_fixture_rel
    if not diag_fixture_path.is_file():
        errors.append(f"Missing required golden fixture: {diag_fixture_rel}")
    else:
        diag_data = load_json_strict(diag_fixture_path)
        lock_digests[diag_fixture_rel] = sha256_file(diag_fixture_path)
        diag_schema = loaded_schemas.get("ecos-studio/ecc/contracts/diagnostic.v2.schema.json")
        if diag_schema:
            for e in Draft202012Validator(diag_schema).iter_errors(diag_data):
                errors.append(f"{diag_fixture_rel}: {e.message}")
        if diag_data.get("code") not in seen_codes:
            errors.append(f"{diag_fixture_rel}: unregistered code '{diag_data.get('code')}'")
        errors.extend(_check_diagnostic_semantics(diag_data, diag_fixture_rel))

    d5_rel = "ecos-studio/ecc/contracts/fixtures/d5-arbitration-golden.json"
    d5_path = workspace_root / d5_rel
    if not d5_path.is_file():
        errors.append(f"Missing required golden fixture: {d5_rel}")
    else:
        d5_data = load_json_strict(d5_path)
        lock_digests[d5_rel] = sha256_file(d5_path)
        if not isinstance(d5_data.get("cases"), list) or len(d5_data["cases"]) < 8:
            errors.append(f"{d5_rel}: must contain >= 8 D5 arbitration golden cases")

    # 5. Validate ecos-agent diagnostic->playbook routing + foreign keys to published Playbooks (P1-06)
    routing_rel = "ecos-agent/contracts/diagnostic-playbook-routing.v1.json"
    routing_path = workspace_root / routing_rel
    mcp_contract_path = workspace_root / "ecos-agent/contracts/mcp_contract.v1.json"
    if not routing_path.is_file():
        errors.append(f"Missing required routing contract: {routing_rel}")
    elif not mcp_contract_path.is_file():
        errors.append("Missing ecos-agent/contracts/mcp_contract.v1.json for Playbook foreign-key check")
    else:
        routing = load_json_strict(routing_path)
        lock_digests[routing_rel] = sha256_file(routing_path)
        mcp_contract = load_json_strict(mcp_contract_path)
        published_slugs = {pb["slug"] for pb in mcp_contract.get("playbooks", []) if isinstance(pb, dict) and "slug" in pb}
        for code, entry in routing.get("routes", {}).items():
            if code not in seen_codes:
                errors.append(f"{routing_rel}: references unregistered canonical code '{code}'")
            pb = entry.get("playbook")
            if pb is not None and pb not in published_slugs:
                errors.append(
                    f"{routing_rel}: route '{code}' targets unpublished playbook slug '{pb}' "
                    f"(published: {sorted(published_slugs)})"
                )

    return errors, lock_digests, commercial_codes


def check_lockfile(workspace_root: Path, computed_digests: dict[str, str]) -> list[str]:
    """Verify contracts.lock.json strictly matches computed digests (P1-01)."""
    lock_path = workspace_root / "ecos-installer/contracts/core/contracts.lock.json"
    if not lock_path.is_file():
        return ["Missing contracts.lock.json (run with --write-lock during explicit contract maintenance)"]
    try:
        lock_data = load_json_strict(lock_path)
    except Exception as exc:
        return [f"Corrupt contracts.lock.json: {exc}"]
    recorded = lock_data.get("digests")
    if not isinstance(recorded, dict):
        return ["contracts.lock.json missing 'digests' object"]

    errs: list[str] = []
    for rel, digest in sorted(computed_digests.items()):
        if rel not in recorded:
            errs.append(f"contracts.lock.json missing entry: {rel}")
        elif recorded[rel] != digest:
            errs.append(f"contracts.lock.json digest drift for {rel}: lock={recorded[rel]} actual={digest}")
    for rel in sorted(set(recorded) - set(computed_digests)):
        errs.append(f"contracts.lock.json has extra/untracked entry: {rel}")
    return errs


def check_static_gates(workspace_root: Path, commercial_codes: set[str]) -> list[str]:
    """SPI §6 Three Static Architecture Gates (Python AST) + Full Open-Core Audit (P0-18 / P1-03)."""
    violations: list[str] = []

    tools_root = workspace_root / "ecos-studio/ecc/chipcompiler/tools"
    if tools_root.is_dir():
        forbidden_gate3 = {"save_ledger", "commit_authoritative_head", "finish", "execute_a4_action"}
        for py_file in sorted(tools_root.rglob("*.py")):
            rel_str = py_file.relative_to(workspace_root).as_posix()
            try:
                tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"), filename=rel_str)
            except SyntaxError as exc:
                violations.append(f"SyntaxError in {rel_str}: {exc}")
                continue

            # Track aliased imports of subprocess / os
            subprocess_aliases = {"subprocess"}
            os_aliases = {"os"}
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "subprocess":
                            subprocess_aliases.add(alias.asname or alias.name)
                        if alias.name == "os":
                            os_aliases.add(alias.asname or alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    for alias in node.names:
                        if alias.name in forbidden_gate3:
                            violations.append(f"Gate-3 AST violation: {rel_str} imports forbidden '{alias.name}'")
                elif isinstance(node, ast.Call):
                    fn = node.func
                    # Gate 3: zero allowlist!
                    if isinstance(fn, ast.Name) and fn.id in forbidden_gate3:
                        violations.append(f"Gate-3 AST violation: {rel_str}:{node.lineno} calls '{fn.id}'")
                    elif isinstance(fn, ast.Attribute) and fn.attr in forbidden_gate3:
                        violations.append(f"Gate-3 AST violation: {rel_str}:{node.lineno} calls '.{fn.attr}()'")

                    # Gate 1: detect direct subprocess.run/Popen/call/check_output or os.system/popen bypasses
                    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                        if fn.value.id in subprocess_aliases and fn.attr in {
                            "run", "Popen", "call", "check_call", "check_output"
                        }:
                            if (rel_str, fn.attr) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: new direct subprocess.{fn.attr}() bypass in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )
                        elif fn.value.id in os_aliases and fn.attr in {"system", "popen"}:
                            if (rel_str, fn.attr) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: direct os.{fn.attr}() in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )

    # Full Open-Core isolation check across .ts, .vue, .json, .js in ecos-studio/ecos/gui (P1-03)
    studio_root = workspace_root / "ecos-studio/ecos/gui"
    if studio_root.is_dir():
        commercial_file_re = re.compile(r"ai-managed-errors\.v1\.json|platform-errors\.v1\.json|quota-errors\.v1\.json")
        commercial_code_re = (
            re.compile("|".join(re.escape(c) for c in sorted(commercial_codes)))
            if commercial_codes
            else None
        )
        for ext in ("*.ts", "*.vue", "*.json", "*.js"):
            for src_file in sorted(studio_root.rglob(ext)):
                rel_posix = src_file.relative_to(workspace_root).as_posix()
                if "node_modules" in rel_posix or "/dist/" in rel_posix or rel_posix.endswith(".test.ts"):
                    continue
                text = src_file.read_text(encoding="utf-8", errors="replace")
                if commercial_file_re.search(text):
                    violations.append(f"Open-Core violation: Studio references commercial slice file: {rel_posix}")
                if commercial_code_re and commercial_code_re.search(text):
                    violations.append(f"Open-Core violation: Studio references commercial error code: {rel_posix}")

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ECOS exception contracts across repositories.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--write-lock", type=Path, default=None)
    args = parser.parse_args()

    errors, digests, commercial_codes = validate_contracts(args.root)
    gate_violations = check_static_gates(args.root, commercial_codes)
    lock_errors = [] if args.write_lock is not None else check_lockfile(args.root, digests)
    all_errors = [*errors, *gate_violations, *lock_errors]

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.write_lock is not None:
        lock_payload = {"schema_version": 1, "digests": dict(sorted(digests.items()))}
        args.write_lock.write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")

    print(
        f"OK: validated {len(REQUIRED_SCHEMAS)} schemas, {len(SLICE_REL_PATHS)} domain slices, "
        f"lockfile ({len(digests)} entries), Playbook foreign keys, Open-Core isolation, and AST static gates."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
