"""Offline transition checks using a local ECC tool index fixture."""

import json
import runpy
import tempfile
import unittest
from pathlib import Path

validator = runpy.run_path(
    Path(__file__).resolve().parents[2] / "contracts/core/validate_contracts.py"
)


class ToolContracts(unittest.TestCase):
    def test_legacy_placeopt_and_transition_indexes(self):
        common = ["ecc", "kepler_formal", "klayout_tool", "yosys"]
        legacy = ["ecc_dreamplace", "ecc_sizer"]
        for engines in [["ecc_placeopt"], legacy, [*legacy, "ecc_placeopt"], ["ecc_sizer"]]:
            with self.subTest(engines=engines), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tools = root / "ecos-studio/ecc/chipcompiler/tools"
                names = sorted(common + engines)
                for name in names:
                    folder = tools / name
                    folder.mkdir(parents=True)
                    (folder / "tool.toml").write_text(f'name = "{name}"\n')
                (tools / "build_tool_index.py").write_text(
                    "def build_tool_index(root):\n"
                    "    return sorted(p.parent.name for p in root.glob('*/tool.toml'))\n"
                )
                index = tools / "tool-index.v1.json"
                index.write_text(json.dumps(names))
                digests = {}
                check = validator["_validate_tool_manifests_and_index"]
                errors = check(root, None, digests)
                self.assertEqual(bool(errors), engines == ["ecc_sizer"], errors)
                self.assertEqual(len(digests), len(names) + 1)
                index.write_text("[]")
                self.assertIn("drifted", " ".join(check(root, None, {})))

    def test_diagnostic_rerun_steps(self):
        check = validator["_check_diagnostic_semantics"]
        for step in ["place_opt", "ccopt", "route_opt", "timing_optimization", "unknown"]:
            result = check({"actions": [{"rerun_from_step": step}]}, "fixture")
            self.assertEqual(bool(result), step == "unknown", result)
