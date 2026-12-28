#!/usr/bin/env python3
"""Cross-repository ECOS exception contract, lockfile, semantic, Open-Core & AST gate validator.

Enforces (ADR-D1, SPI §6, P0-18/19, P1-01..06, P1-N01..04):
1. Fail-closed JSON Schema 2020-12 meta-validation (`Draft202012Validator.check_schema()`) + duplicate key rejection.
2. Strict `contracts.lock.json` verification on every run (fails on missing, extra, or drifted SHA-256), including
   `mcp_contract.v1.json`, all discovered `tool.toml` manifests, and compiled `tool-index.v1.json`.
3. Required golden fixtures (EcosError, DiagnosticRecord v2, D5 arbitration golden executed with all stop_decisions
   permutations) + cross-field semantic checks + SemVer range validation.
4. Schema validation of ALL real `ecos-studio/ecc/chipcompiler/tools/*/tool.toml` files against
   `tool-manifest.v1.schema.json` + zero-drift verification of `tool-index.v1.json`.
5. Foreign-key verification of `ecos-agent/contracts/diagnostic-playbook-routing.v1.json` against published Playbook slugs.
6. Full Open-Core isolation audit across `.ts`, `.vue`, `.json`, `.js` (including package manifests) in `ecos-studio/ecos/gui`,
   plus standalone `--public-only` validation mode for open-core repositories.
7. Python AST Static Architecture Gates 1, 2, 3 + producer canonical code registration check across all tool extractors.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

PUBLIC_SLICE_REL_PATHS = [
    "ecos-installer/contracts/installer/errors.v1.json",
    "ecos-studio/ecc/contracts/eda-errors.v1.json",
    "ecos-studio/ecc-fe/contracts/fe-errors.v1.json",
    "mpc-user-kit/contracts/mpc-errors.v1.json",
    "ecos-agent/contracts/mcp-errors.v1.json",
    "ecos-studio/ecos/gui/contracts/desktop-errors.v1.json",
    "ecos-studio/ecos/gui/contracts/viewer-errors.v1.json",
]

COMMERCIAL_SLICE_REL_PATHS = [
    "ecc_web/contracts/platform-errors.v1.json",
    "ecc_web/contracts/quota-errors.v1.json",
    "ecc_web/contracts/ai-provider-errors.v1.json",
    "ecc_web/contracts/ai-managed-errors.v1.json",
    "ecos-factory/packages/eda-contract/errors.v1.json",
]

SLICE_REL_PATHS = [*PUBLIC_SLICE_REL_PATHS, *COMMERCIAL_SLICE_REL_PATHS]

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

EXTERNAL_CONTRACT_REPOS = [
    "ecos-studio/ecc",
    "ecos-studio/ecc-fe",
    "mpc-user-kit",
    "ecos-agent",
    "ecc_web",
    "ecos-factory",
    "ecos-studio",
]

KNOWN_FLOW_STEPS = {
    "synthesis",
    "lec",
    "pre_floorplan",
    "init_floorplan",
    "floorplan",
    "macro_placement",
    "post_floorplan",
    # Unified PlaceOpt stages and the legacy per-step diagnostic targets coexist.
    "placeopt",
    "place_opt",
    "ccopt",
    "route_opt",
    "place_opt_unified",
    "ccopt_unified",
    "route_opt_unified",
    "unified_flow",
    "preplace",
    "placement",
    "diff_opt",
    "diff_sizing",
    "cts",
    "legalization",
    "timing_optimization",
    "routing",
    "filler",
    "lvs",
    "drc",
    "antenna_check",
    "post_route_lec",
    "rcx",
    "sta",
    "power_analysis",
    "emir",
    "harden",
    "gds_preview",
    "chip_finish",
    "dummy_fill",
    "gds_drc",
    "density_check",
    "gds_antenna",
    "gds_lvs",
}

# Gate 1 pinned legacy direct-subprocess call sites (shrunk from 12 -> 8 -> 0; zero bypasses permitted).
GATE1_LEGACY_CALLSITE_BASELINE: set[tuple[str, str]] = set()

CANONICAL_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?$")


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


def _parse_semver(ver: str) -> tuple[int, int, int] | None:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", ver.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _check_semver_requirement(req: str, actual: str) -> bool:
    """Strict SemVer compatibility check for requires_core (P1-02)."""
    actual_t = _parse_semver(actual)
    if actual_t is None:
        return False
    req = req.strip()
    if req.startswith("^"):
        req_t = _parse_semver(req[1:])
        if req_t is None:
            return False
        if req_t[0] > 0:
            return actual_t[0] == req_t[0] and actual_t >= req_t
        if req_t[1] > 0:
            return actual_t[0] == 0 and actual_t[1] == req_t[1] and actual_t >= req_t
        return actual_t == req_t
    if req.startswith(">="):
        req_t = _parse_semver(req[2:])
        if req_t is None:
            return False
        return actual_t[0] == req_t[0] and actual_t >= req_t
    if req.startswith("="):
        req_t = _parse_semver(req[1:])
        return req_t is not None and actual_t == req_t
    req_t = _parse_semver(req)
    return req_t is not None and actual_t[0] == req_t[0] and actual_t >= req_t


def _check_ecos_error_semantics(data: dict[str, Any], label: str) -> list[str]:
    errs: list[str] = []
    if data.get("retryable") is True and data.get("retry_mode") == "never":
        errs.append(f"{label}: semantic conflict retryable=true with retry_mode='never'")
    if data.get("retryable") is False and data.get("retry_mode") == "same_input":
        errs.append(f"{label}: semantic conflict retryable=false with retry_mode='same_input'")
    return errs


_KNOWN_ACTION_ALLOWED_PARAMS: dict[str, set[str]] = {
    "open_step_log": {"step_id", "artifact_ref", "line", "tail_lines"},
    "open_step_report": {"step_id", "artifact_ref", "section"},
    "export_diagnostic_bundle": {"attempt_id", "projection"},
    "open_rtl_source": {"artifact_ref", "line", "column"},
    "open_layout_marker": {"generation_id", "layer", "rule"},
    "recreate_workspace": {"source_workspace_id", "preserve_rtl"},
}


def _check_diagnostic_semantics(data: dict[str, Any], label: str) -> list[str]:
    errs: list[str] = []
    if data.get("origin") == "runtime_fact" and not data.get("termination_refs"):
        errs.append(f"{label}: origin='runtime_fact' requires non-empty termination_refs")
    producer = data.get("producer") or {}
    for act in data.get("actions", []):
        if producer.get("rule_maturity") == "experimental" and act.get("tier") == "auto":
            errs.append(
                f"{label}: experimental rule_maturity forbids tier='auto' action '{act.get('id')}'"
            )
        if data.get("category") == "tool_crash" and act.get("tier") == "auto":
            errs.append(
                f"{label}: tool_crash category forbids tier='auto' action '{act.get('id')}'"
            )
        rerun_step = act.get("rerun_from_step")
        if rerun_step is not None and rerun_step not in KNOWN_FLOW_STEPS:
            errs.append(
                f"{label}: action '{act.get('id')}' has unknown rerun_from_step '{rerun_step}'"
            )
        if act.get("ui_target") == "open_params" and act.get("tier") == "auto":
            errs.append(
                f"{label}: ui_target='open_params' action '{act.get('id')}' cannot be tier='auto'"
            )
        # P1-04: Enforce closed parameter sets on registered known actions.
        act_id = act.get("id")
        if act_id in _KNOWN_ACTION_ALLOWED_PARAMS and isinstance(act.get("params"), dict):
            extra_keys = set(act["params"].keys()) - _KNOWN_ACTION_ALLOWED_PARAMS[act_id]
            if extra_keys:
                errs.append(
                    f"{label}: action '{act_id}' contains forbidden unknown params {sorted(extra_keys)}"
                )
    tags = data.get("privacy_tags") or {}
    if "credential" in tags.get("data_types", []) or tags.get("sensitivity") == "secret":
        if "support_export" in tags.get("allowed_purposes", []):
            errs.append(f"{label}: secret/credential diagnostic cannot allow support_export")
        if "display" in tags.get("handling", []):
            errs.append(f"{label}: secret/credential diagnostic cannot use handling='display'")
    return errs


def _collect_repo_revisions(workspace_root: Path, public_only: bool) -> dict[str, str]:
    revs: dict[str, str] = {}
    repos = [
        r for r in EXTERNAL_CONTRACT_REPOS if not (public_only and r in {"ecc_web", "ecos-factory"})
    ]
    for rel in repos:
        repo_path = workspace_root / rel
        if not (repo_path / ".git").exists():
            continue
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            revs[rel] = proc.stdout.strip()
    return revs


def _load_module_direct(name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module {name} from {file_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _validate_d5_golden_execution(
    workspace_root: Path, d5_data: dict[str, Any], d5_rel: str
) -> list[str]:
    """Execute ALL golden D5 cases + stop_decisions permutations through ECC's Python arbiter (P1-02)."""
    arb_path = workspace_root / "ecos-studio/ecc/chipcompiler/engine/step/arbitration.py"
    if not arb_path.is_file():
        return [f"{d5_rel}: missing {arb_path} for D5 golden execution check"]
    try:
        arb_mod = _load_module_direct("_ecos_validate_arbitration", arb_path)
        resolve_attempt_outcome = arb_mod.resolve_attempt_outcome
    except Exception as exc:
        return [f"{d5_rel}: unable to load resolve_attempt_outcome: {exc}"]

    errs: list[str] = []
    cases = d5_data.get("cases")
    if not isinstance(cases, list) or len(cases) < 8:
        return [f"{d5_rel}: must contain >= 8 D5 arbitration golden cases"]

    for case in cases:
        cid = case.get("id", "<unknown>")
        try:
            baseline = resolve_attempt_outcome(
                case["execution_facts"],
                case["stop_decisions"],
                case["committed_results"],
                case["resource_evidence"],
            ).to_dict()
        except Exception as exc:
            errs.append(f"{d5_rel}: case '{cid}' raised exception: {exc}")
            continue

        for key, expected_val in (case.get("expected") or {}).items():
            if baseline.get(key) != expected_val:
                errs.append(
                    f"{d5_rel}: case '{cid}' expected {key}={expected_val!r}, got {baseline.get(key)!r}"
                )

        for perm in itertools.permutations(case["stop_decisions"]):
            res = resolve_attempt_outcome(
                case["execution_facts"],
                list(perm),
                case["committed_results"],
                case["resource_evidence"],
            ).to_dict()
            if res != baseline:
                errs.append(
                    f"{d5_rel}: case '{cid}' is NOT order-independent across stop_decisions permutations"
                )
                break
    return errs


def _validate_tool_manifests_and_index(
    workspace_root: Path,
    manifest_schema: dict[str, Any] | None,
    lock_digests: dict[str, str],
) -> list[str]:
    """Validate ALL tool.toml manifests against frozen tool-manifest.v1.schema.json and verify tool-index.v1.json (P0-19/P1-N03)."""
    errs: list[str] = []
    tools_root = workspace_root / "ecos-studio/ecc/chipcompiler/tools"
    if not tools_root.is_dir():
        return ["Missing ecos-studio/ecc/chipcompiler/tools directory"]

    manifest_validator = None
    if manifest_schema is not None:
        from jsonschema import Draft202012Validator

        manifest_validator = Draft202012Validator(manifest_schema)
    toml_files = sorted(tools_root.glob("*/tool.toml"))
    # Replacing DreamPlace and Sizer with one adapter reduces six tools to five.
    minimum = 5 if any(path.parent.name == "ecc_placeopt" for path in toml_files) else 6
    if len(toml_files) < minimum:
        errs.append(
            f"Expected >= {minimum} tool.toml manifests under {tools_root}, found {len(toml_files)}"
        )

    for toml_path in toml_files:
        rel = toml_path.relative_to(workspace_root).as_posix()
        lock_digests[rel] = sha256_file(toml_path)
        try:
            raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errs.append(f"Invalid TOML in {rel}: {exc}")
            continue
        if manifest_validator is not None:
            for err in manifest_validator.iter_errors(raw):
                errs.append(
                    f"{rel}: tool-manifest schema error at {'/'.join(map(str, err.path))}: {err.message}"
                )

    index_rel = "ecos-studio/ecc/chipcompiler/tools/tool-index.v1.json"
    index_path = workspace_root / index_rel
    if not index_path.is_file():
        errs.append(f"Missing compiled tool index: {index_rel}")
        return errs
    lock_digests[index_rel] = sha256_file(index_path)

    # Recompute expected tool index directly using build_tool_index.py (zero external package deps!)
    builder_path = tools_root / "build_tool_index.py"
    try:
        recorded_index = load_json_strict(index_path)
        builder_mod = _load_module_direct("_ecos_validate_build_tool_index", builder_path)
        expected_index = builder_mod.build_tool_index(tools_root)
        if recorded_index != expected_index:
            errs.append(
                f"{index_rel}: drifted from source tool.toml manifests; rerun `python -m chipcompiler.tools.build_tool_index`"
            )
    except Exception as exc:
        errs.append(f"{index_rel}: failed to verify against live build_tool_index(): {exc}")

    return errs


def validate_contracts(
    workspace_root: Path,
    *,
    public_only: bool = False,
) -> tuple[list[str], dict[str, str], set[str], set[str]]:
    from jsonschema import Draft202012Validator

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
        return errors, lock_digests, commercial_codes, set()
    try:
        taxonomy = load_json_strict(taxonomy_path)
    except Exception as exc:
        errors.append(f"Invalid taxonomy JSON: {exc}")
        return errors, lock_digests, commercial_codes, set()
    lock_digests[taxonomy_rel] = sha256_file(taxonomy_path)

    valid_categories = set(taxonomy["categories"])
    ns_grants = taxonomy["namespace_owners"]
    core_version = str(taxonomy.get("core_version") or "1.0.0")

    seen_codes: dict[str, str] = {}
    raw_common = taxonomy.get("core_codes") or taxonomy.get("common_codes") or {}
    common_pairs = (
        raw_common.items() if isinstance(raw_common, dict) else ((c["code"], c) for c in raw_common)
    )
    for code, common in common_pairs:
        if common["category"] not in valid_categories:
            errors.append(f"taxonomy core code {code}: invalid category {common['category']}")
        seen_codes[code] = "core:taxonomy"

    slice_schema = loaded_schemas.get("ecos-installer/contracts/core/domain-slice.v1.schema.json")
    slice_validator = Draft202012Validator(slice_schema) if slice_schema else None

    active_slices = PUBLIC_SLICE_REL_PATHS if public_only else SLICE_REL_PATHS

    # 3. Validate domain slices
    for rel in active_slices:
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
                errors.append(
                    f"{rel}: schema error at {'/'.join(map(str, err.path))}: {err.message}"
                )

        # Verify full SemVer range compatibility for requires_core (P1-02)
        req_core = str(data.get("requires_core") or "")
        if not _check_semver_requirement(req_core, core_version):
            errors.append(
                f"{rel}: requires_core '{req_core}' incompatible with core_version '{core_version}'"
            )

        owner = data.get("owner")
        visibility = data.get("visibility")
        if public_only and visibility == "commercial":
            errors.append(f"{rel}: commercial slice forbidden in --public-only mode")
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
                errors.append(
                    f"Duplicate canonical code '{code}' in {rel} (already in {seen_codes[code]})"
                )
            seen_codes[code] = rel

            if visibility == "commercial":
                commercial_codes.add(code)

            if entry["category"] not in valid_categories:
                errors.append(
                    f"{rel}: code '{code}' uses unregistered category '{entry['category']}'"
                )

            matched_grant = None
            for prefix, grant in ns_grants.items():
                if code == prefix or code.startswith(prefix + "."):
                    if matched_grant is None or len(prefix) > len(matched_grant[0]):
                        matched_grant = (prefix, grant)
            if matched_grant is None:
                errors.append(
                    f"{rel}: code '{code}' has no authorized namespace grant in taxonomy.v1.json"
                )
            else:
                _, grant = matched_grant
                if grant["owner"] != owner:
                    errors.append(
                        f"{rel}: code '{code}' owner '{owner}' != authorized owner '{grant['owner']}'"
                    )
                if grant["visibility"] == "commercial" and visibility != "commercial":
                    errors.append(
                        f"{rel}: commercial namespace code '{code}' declared in non-commercial slice"
                    )

    # 4. Require and validate ALL golden fixtures + semantic rules + D5 execution (P1-02 / P1-04)
    err_fixture_rel = "ecos-installer/contracts/core/fixtures/valid-ecos-error.json"
    err_fixture_path = workspace_root / err_fixture_rel
    if not err_fixture_path.is_file():
        errors.append(f"Missing required golden fixture: {err_fixture_rel}")
    else:
        err_data = load_json_strict(err_fixture_path)
        lock_digests[err_fixture_rel] = sha256_file(err_fixture_path)
        env_schema = loaded_schemas.get(
            "ecos-installer/contracts/core/error-envelope.v1.schema.json"
        )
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
        errors.extend(_validate_d5_golden_execution(workspace_root, d5_data, d5_rel))

    # 5. Validate all discovered tool.toml manifests + compiled tool-index.v1.json (P0-19 / P1-N03)
    errors.extend(
        _validate_tool_manifests_and_index(
            workspace_root,
            loaded_schemas.get("ecos-studio/ecc/contracts/tool-manifest.v1.schema.json"),
            lock_digests,
        )
    )

    # 6. Validate ecos-agent diagnostic->playbook routing + lock mcp_contract.v1.json (P1-01 / P1-06)
    routing_rel = "ecos-agent/contracts/diagnostic-playbook-routing.v1.json"
    routing_path = workspace_root / routing_rel
    mcp_contract_rel = "ecos-agent/contracts/mcp_contract.v1.json"
    mcp_contract_path = workspace_root / mcp_contract_rel
    if not routing_path.is_file():
        errors.append(f"Missing required routing contract: {routing_rel}")
    elif not mcp_contract_path.is_file():
        errors.append(f"Missing {mcp_contract_rel} for Playbook foreign-key check")
    else:
        routing = load_json_strict(routing_path)
        lock_digests[routing_rel] = sha256_file(routing_path)
        mcp_contract = load_json_strict(mcp_contract_path)
        lock_digests[mcp_contract_rel] = sha256_file(mcp_contract_path)
        published_slugs = {
            pb["slug"]
            for pb in mcp_contract.get("playbooks", [])
            if isinstance(pb, dict) and "slug" in pb
        }
        for code, entry in routing.get("routes", {}).items():
            if code not in seen_codes:
                errors.append(f"{routing_rel}: references unregistered canonical code '{code}'")
            pb = entry.get("playbook")
            if pb is not None and pb not in published_slugs:
                errors.append(
                    f"{routing_rel}: route '{code}' targets unpublished playbook slug '{pb}' "
                    f"(published: {sorted(published_slugs)})"
                )

    return errors, lock_digests, commercial_codes, set(seen_codes.keys())


def check_lockfile(
    workspace_root: Path, computed_digests: dict[str, str], *, public_only: bool = False
) -> list[str]:
    """Verify contracts.lock.json strictly matches computed digests and has repo_revisions (P1-01)."""
    lock_path = workspace_root / "ecos-installer/contracts/core/contracts.lock.json"
    if not lock_path.is_file():
        return [
            "Missing contracts.lock.json (run with --write-lock during explicit contract maintenance)"
        ]
    try:
        lock_data = load_json_strict(lock_path)
    except Exception as exc:
        return [f"Corrupt contracts.lock.json: {exc}"]
    recorded = lock_data.get("digests")
    if not isinstance(recorded, dict):
        return ["contracts.lock.json missing 'digests' object"]

    errs: list[str] = []
    if not public_only:
        repo_revs = lock_data.get("repo_revisions")
        expected_repos = list(EXTERNAL_CONTRACT_REPOS)
        if not isinstance(repo_revs, dict) or not repo_revs:
            errs.append("contracts.lock.json missing non-empty 'repo_revisions' map (P1-01)")
        else:
            # P1-01: Enforce COMPLETE expected repo revision set (fail closed if actual_revs is empty or incomplete!).
            actual_revs = _collect_repo_revisions(workspace_root, public_only=False)
            for repo in sorted(expected_repos):
                actual_sha = actual_revs.get(repo)
                rec_sha = repo_revs.get(repo)
                if not actual_sha or actual_sha == "unknown":
                    errs.append(
                        f"Unable to resolve live git revision for expected contract repo '{repo}' (P1-01)"
                    )
                elif not rec_sha:
                    errs.append(f"contracts.lock.json missing repo_revisions entry for '{repo}'")
                elif rec_sha != actual_sha:
                    errs.append(
                        f"contracts.lock.json repo_revisions drift for '{repo}': lock={rec_sha} actual={actual_sha}"
                    )
        for rel, digest in sorted(computed_digests.items()):
            if rel not in recorded:
                errs.append(f"contracts.lock.json missing entry: {rel}")
            elif recorded[rel] != digest:
                errs.append(
                    f"contracts.lock.json digest drift for {rel}: lock={recorded[rel]} actual={digest}"
                )
        for rel in sorted(set(recorded) - set(computed_digests)):
            errs.append(f"contracts.lock.json has extra/untracked entry: {rel}")
    else:
        for rel, digest in sorted(computed_digests.items()):
            if rel not in recorded:
                errs.append(f"contracts.lock.json missing public entry: {rel}")
            elif recorded[rel] != digest:
                errs.append(
                    f"contracts.lock.json digest drift for {rel}: lock={recorded[rel]} actual={digest}"
                )
    return errs


def _check_extractor_canonical_codes(
    tree: ast.AST,
    rel_str: str,
    registered_codes: set[str],
) -> list[str]:
    """AST scan producer extractors for emitted canonical codes (P0-18)."""
    violations: list[str] = []
    code_kw_names = {"code", "primary_code", "canonical_code", "error_code"}
    for node in ast.walk(tree):
        # Keyword arguments like code="formal.not_equivalent"
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if (
                    kw.arg in code_kw_names
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    val = kw.value.value
                    if CANONICAL_CODE_RE.match(val) and val not in registered_codes:
                        violations.append(
                            f"Producer code violation: {rel_str}:{node.lineno} emits unregistered canonical code '{val}'"
                        )
        # Dict literals like {"code": "formal.not_equivalent"}
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if (
                    isinstance(k, ast.Constant)
                    and k.value in code_kw_names
                    and isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                ):
                    val = v.value
                    if CANONICAL_CODE_RE.match(val) and val not in registered_codes:
                        violations.append(
                            f"Producer code violation: {rel_str}:{node.lineno} emits unregistered canonical code '{val}'"
                        )
    return violations


def check_static_gates(
    workspace_root: Path,
    commercial_codes: set[str],
    registered_codes: set[str],
    *,
    public_only: bool = False,
) -> list[str]:
    """SPI §6 Three Static Architecture Gates (Python AST) + Producer Code Check + Full Open-Core Audit (P0-18 / P1-03)."""
    violations: list[str] = []

    tools_root = workspace_root / "ecos-studio/ecc/chipcompiler/tools"
    if tools_root.is_dir():
        forbidden_gate3 = {
            "save_ledger",
            "commit_authoritative_head",
            "finish",
            "execute_a4_action",
        }
        subprocess_funcs = {"run", "Popen", "call", "check_call", "check_output"}
        os_funcs = {"system", "popen"}

        for py_file in sorted(tools_root.rglob("*.py")):
            rel_str = py_file.relative_to(workspace_root).as_posix()
            try:
                tree = ast.parse(
                    py_file.read_text(encoding="utf-8", errors="replace"), filename=rel_str
                )
            except SyntaxError as exc:
                violations.append(f"SyntaxError in {rel_str}: {exc}")
                continue

            if py_file.name in {"extractor.py", "adapter.py"}:
                violations.extend(_check_extractor_canonical_codes(tree, rel_str, registered_codes))

            # Track both `import subprocess as sp` AND `from subprocess import run as r` aliases (P0-18)
            subprocess_aliases = {"subprocess"}
            os_aliases = {"os"}
            direct_subprocess_fn_aliases: dict[str, str] = {}
            direct_os_fn_aliases: dict[str, str] = {}

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "subprocess":
                            subprocess_aliases.add(alias.asname or alias.name)
                        if alias.name == "os":
                            os_aliases.add(alias.asname or alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    for alias in node.names:
                        local_name = alias.asname or alias.name
                        if alias.name in forbidden_gate3:
                            violations.append(
                                f"Gate-3 AST violation: {rel_str} imports forbidden '{alias.name}'"
                            )
                        if node.module == "subprocess" and alias.name in subprocess_funcs:
                            direct_subprocess_fn_aliases[local_name] = alias.name
                        if node.module == "os" and alias.name in os_funcs:
                            direct_os_fn_aliases[local_name] = alias.name
                elif isinstance(node, ast.Call):
                    fn = node.func
                    # Gate 3: zero allowlist!
                    if isinstance(fn, ast.Name) and fn.id in forbidden_gate3:
                        violations.append(
                            f"Gate-3 AST violation: {rel_str}:{node.lineno} calls '{fn.id}'"
                        )
                    elif isinstance(fn, ast.Attribute) and fn.attr in forbidden_gate3:
                        violations.append(
                            f"Gate-3 AST violation: {rel_str}:{node.lineno} calls '.{fn.attr}()'"
                        )

                    # Gate 1: direct attribute call or aliased from-import call
                    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                        if fn.value.id in subprocess_aliases and fn.attr in subprocess_funcs:
                            if (rel_str, fn.attr) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: new direct subprocess.{fn.attr}() bypass in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )
                        elif fn.value.id in os_aliases and fn.attr in os_funcs:
                            if (rel_str, fn.attr) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: direct os.{fn.attr}() in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )
                    elif isinstance(fn, ast.Name):
                        if fn.id in direct_subprocess_fn_aliases:
                            orig = direct_subprocess_fn_aliases[fn.id]
                            if (rel_str, orig) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: aliased subprocess.{orig}() ('{fn.id}') in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )
                        elif fn.id in direct_os_fn_aliases:
                            orig = direct_os_fn_aliases[fn.id]
                            if (rel_str, orig) not in GATE1_LEGACY_CALLSITE_BASELINE:
                                violations.append(
                                    f"Gate-1 AST violation: aliased os.{orig}() ('{fn.id}') in {rel_str}:{node.lineno}; use ManagedToolRunner"
                                )

    # Gate 2: Consumer UI layers must not hardcode raw EDA engine root-cause regexes
    ui_roots = [
        workspace_root / "ecc_web/apps/web/src",
        workspace_root / "ecos-studio/ecos/gui/apps/renderer/src",
    ]
    raw_eda_rule_re = re.compile(
        r"std::bad_alloc|SIGSEGV|Difference was found|PartiallyProved|No difference was found"
    )
    for ui_root in ui_roots:
        if not ui_root.is_dir():
            continue
        for ext in ("*.ts", "*.vue"):
            for src_file in sorted(ui_root.rglob(ext)):
                rel_posix = src_file.relative_to(workspace_root).as_posix()
                if rel_posix.endswith(".test.ts"):
                    continue
                if raw_eda_rule_re.search(src_file.read_text(encoding="utf-8", errors="replace")):
                    violations.append(
                        f"Gate-2 violation: UI consumer embeds raw EDA tool log pattern in {rel_posix}"
                    )

    # P0-18 / P1-N11: Producer canonical-code gate for Web HTTP ErrorTranslator (`ecc_web/apps/api/src/errors.ts`)
    # and Factory receipt mapper (`ecos-factory/apps/web/src/eda/receipt.ts`), plus exit-code metadata consistency!
    web_errors_path = workspace_root / "ecc_web/apps/api/src/errors.ts"
    if not public_only and registered_codes and web_errors_path.is_file():
        web_text = web_errors_path.read_text(encoding="utf-8", errors="replace")
        emitted_code_re = re.compile(
            r"(?:diagnosticCode\s*:\s*|makeEnvelope\([^,]+,\s*|:\s*\n?\s*)'([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?)'"
        )
        for match in emitted_code_re.finditer(web_text):
            emitted = match.group(1)
            if emitted not in registered_codes:
                line_no = web_text.count("\n", 0, match.start()) + 1
                violations.append(
                    f"Producer code violation (P1-N11): ecc_web/apps/api/src/errors.ts:{line_no} "
                    f"emits unregistered canonical code '{emitted}'"
                )
        # Verify required CLI exit-code mappings are present in errors.ts
        for expected_exit_code in (
            "workspace.busy",
            "workspace.revision_conflict",
            "operation.process_not_running",
            "workspace.contract_incompatible",
            "tool.native_crash",
            "resource.oom_killed",
            "resource.wall_timeout",
        ):
            if f"'{expected_exit_code}'" not in web_text:
                violations.append(
                    f"Producer code violation (P1-N11): ecc_web/apps/api/src/errors.ts missing exit-code mapping for '{expected_exit_code}'"
                )
            elif expected_exit_code not in registered_codes:
                violations.append(
                    f"Registry missing required CLI exit-code canonical code '{expected_exit_code}'"
                )

    factory_receipt_path = workspace_root / "ecos-factory/apps/web/src/eda/receipt.ts"
    if not public_only and registered_codes and factory_receipt_path.is_file():
        fac_text = factory_receipt_path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"code:\s*`factory\.\$\{", fac_text):
            violations.append(
                "Producer code violation (P1-22): ecos-factory/apps/web/src/eda/receipt.ts dynamically constructs unregistered factory.* codes"
            )
        if re.search(r"occurrence_id\s*=\s*`occ_", fac_text):
            violations.append(
                "Producer code violation (P1-22): ecos-factory/apps/web/src/eda/receipt.ts emits 'occ_' instead of schema-required 'err_' occurrence_id prefix"
            )
        for match in re.finditer(r'code:\s*"(factory\.[a-z0-9_]+)"', fac_text):
            code = match.group(1)
            if code not in registered_codes:
                line_no = fac_text.count("\n", 0, match.start()) + 1
                violations.append(
                    f"Producer code violation (P1-22): ecos-factory/apps/web/src/eda/receipt.ts:{line_no} emits unregistered code '{code}'"
                )

    # Full Open-Core isolation check across .ts, .vue, .json, .js, .mjs in ecos-studio/ecos/gui (P1-03)
    studio_root = workspace_root / "ecos-studio/ecos/gui"
    if studio_root.is_dir():
        commercial_file_re = re.compile(
            r"ai-managed-errors\.v1\.json|platform-errors\.v1\.json|quota-errors\.v1\.json|@ecc-web/(?:api|ai-core|platform-store)"
        )
        commercial_code_re = (
            re.compile("|".join(re.escape(c) for c in sorted(commercial_codes)))
            if commercial_codes
            else None
        )
        pruned_dirs = {"node_modules", ".git", "release", "out"}
        allowed_exts = {".ts", ".vue", ".json", ".js", ".mjs"}
        for dirpath, dirnames, filenames in os.walk(studio_root):
            dirnames[:] = sorted(d for d in dirnames if d not in pruned_dirs)
            for fname in sorted(filenames):
                src_file = Path(dirpath) / fname
                if src_file.suffix not in allowed_exts or fname.endswith(".test.ts"):
                    continue
                rel_posix = src_file.relative_to(workspace_root).as_posix()
                text = src_file.read_text(encoding="utf-8", errors="replace")
                if commercial_file_re.search(text):
                    violations.append(
                        f"Open-Core violation: Studio references commercial slice/package: {rel_posix}"
                    )
                if commercial_code_re and commercial_code_re.search(text):
                    violations.append(
                        f"Open-Core violation: Studio references commercial error code: {rel_posix}"
                    )

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate ECOS exception contracts across repositories."
    )
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--write-lock", type=Path, default=None)
    parser.add_argument(
        "--public-only",
        action="store_true",
        help="Validate only public Open-Core contracts (usable without commercial repos).",
    )
    args = parser.parse_args()

    errors, digests, commercial_codes, registered_codes = validate_contracts(
        args.root,
        public_only=args.public_only,
    )
    gate_violations = check_static_gates(
        args.root,
        commercial_codes,
        registered_codes,
        public_only=args.public_only,
    )
    lock_errors = (
        []
        if args.write_lock is not None
        else check_lockfile(args.root, digests, public_only=args.public_only)
    )
    all_errors = [*errors, *gate_violations, *lock_errors]

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.write_lock is not None:
        lock_payload = {
            "schema_version": 1,
            "repo_revisions": _collect_repo_revisions(args.root, public_only=args.public_only),
            "digests": dict(sorted(digests.items())),
        }
        args.write_lock.write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")

    tool_count = sum(path.endswith("/tool.toml") for path in digests)
    slice_count = len(PUBLIC_SLICE_REL_PATHS) if args.public_only else len(SLICE_REL_PATHS)
    print(
        f"OK: validated {len(REQUIRED_SCHEMAS)} schemas, {slice_count} domain slices, "
        f"{tool_count} tool manifests + tool-index, D5 golden permutations, lockfile ({len(digests)} entries), "
        f"Playbook foreign keys, Open-Core isolation, and AST static gates."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
