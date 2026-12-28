from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import output_contract, public_contract


def _outputs(schema: dict) -> dict:
    return {"failure": output_contract.FAILURE_SCHEMA, "tools": {"gm_x": schema}}


class TestDraft(unittest.TestCase):
    def test_one_result_promises_only_ok(self):
        schema = output_contract.draft_schema([{"ok": True, "count": 2, "name": "a"}])
        self.assertEqual(schema["required"], ["ok"])
        self.assertEqual(schema["properties"]["ok"], {"const": True})
        self.assertEqual(schema["properties"]["count"], {"type": "integer"})

    def test_fields_in_every_result_are_required_except_conditional_ones(self):
        schema = output_contract.draft_schema(
            [
                {"ok": True, "count": 1, "total_seconds": 3.0, "extra": "x"},
                {"ok": True, "count": 2.5, "total_seconds": 4.0},
            ]
        )
        self.assertEqual(schema["required"], ["count", "ok"])
        self.assertEqual(schema["properties"]["count"], {"type": "number"})
        self.assertNotIn("extra", schema["required"])

    def test_a_field_only_ever_null_gets_no_type(self):
        schema = output_contract.draft_schema([{"ok": True, "pinned": None}, {"ok": True, "pinned": None}])
        self.assertEqual(schema["properties"]["pinned"], {})
        self.assertIn("pinned", schema["required"])

    def test_maps_keyed_by_data_are_not_named_fields(self):
        schema = output_contract.draft_schema(
            [{"ok": True, "results": {"scripts/a.gml": ["1 x"]}}, {"ok": True, "results": {}}]
        )
        self.assertEqual(schema["properties"]["results"], {"type": "object"})

    def test_smoke_reports_unwrap_expected_refusals_and_skip_crashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "smoke.json"
            report.write_text(
                json.dumps(
                    {
                        "results": [
                            {"tool": "gm_a", "result": {"ok": True, "expected_refusal": True, "result": {"ok": False}}},
                            {"tool": "gm_b", "result": None, "error": "RuntimeError"},
                            {"tool": "gm_c", "result": {"ok": True}},
                        ]
                    }
                )
            )
            (Path(tmp) / "1.jsonl").write_text(json.dumps({"tool": "gm_d", "result": {"ok": True}}) + "\n")
            rows = list(output_contract.read_results([report, Path(tmp)]))
        self.assertEqual(rows, [("gm_a", {"ok": False}), ("gm_c", {"ok": True}), ("gm_d", {"ok": True})])


class TestViolations(unittest.TestCase):
    schema = {
        "type": "object",
        "required": ["ok", "count"],
        "properties": {"ok": {"const": True}, "count": {"type": "integer"}},
    }

    def test_kept_and_broken_success_contracts(self):
        outputs = _outputs(self.schema)
        self.assertEqual(output_contract.violations("gm_x", {"ok": True, "count": 1, "more": []}, outputs), [])
        self.assertTrue(output_contract.violations("gm_x", {"ok": True}, outputs))
        self.assertIn("gm_x.count", output_contract.violations("gm_x", {"ok": True, "count": "1"}, outputs)[0])
        self.assertEqual(output_contract.violations("gm_y", {"ok": True}, outputs), ["gm_y: no output contract"])

    def test_failures_keep_the_shared_envelope(self):
        outputs = _outputs(self.schema)
        self.assertEqual(
            output_contract.violations("gm_x", {"ok": False, "error_code": "tool_failed", "error": "no"}, outputs), []
        )
        self.assertEqual(
            output_contract.violations(
                "gm_x", {"ok": False, "error_code": "tool_failed", "error": {"code": "c", "message": "m"}}, outputs
            ),
            [],
        )
        self.assertTrue(output_contract.violations("gm_x", {"ok": False, "error": "no code"}, outputs))
        # A look at another call's failed run is that tool's success shape.
        self.assertTrue(output_contract.violations("gm_x", {"ok": False, "finished": True}, outputs))

    def test_validate_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            outputs_path = Path(tmp) / "outputs.json"
            outputs_path.write_text(json.dumps(_outputs(self.schema)))
            results = Path(tmp) / "r.jsonl"
            results.write_text(json.dumps({"tool": "gm_x", "result": {"ok": True, "count": 1}}) + "\n")
            with patch.object(output_contract, "OUTPUTS_PATH", outputs_path):
                self.assertEqual(output_contract.main(["--validate", str(results)]), 0)
                results.write_text(json.dumps({"tool": "gm_x", "result": {"ok": True}}) + "\n")
                self.assertEqual(output_contract.main(["--validate", str(results)]), 1)

    def test_draft_command_never_changes_an_existing_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            outputs_path = Path(tmp) / "outputs.json"
            outputs_path.write_text(json.dumps(_outputs(self.schema)))
            results = Path(tmp) / "r.jsonl"
            results.write_text(
                "\n".join(json.dumps({"tool": tool, "result": {"ok": True, "other": 1}}) for tool in ("gm_x", "gm_new"))
            )
            with patch.object(output_contract, "OUTPUTS_PATH", outputs_path):
                self.assertEqual(output_contract.main(["--draft", str(results)]), 0)
            written = json.loads(outputs_path.read_text())
        self.assertEqual(written["tools"]["gm_x"], self.schema)
        self.assertEqual(written["tools"]["gm_new"]["required"], ["ok"])


class TestCompareOutputs(unittest.TestCase):
    old = {
        "type": "object",
        "required": ["ok", "count", "status"],
        "properties": {
            "ok": {"const": True},
            "count": {"type": "integer"},
            "status": {"enum": ["done", "failed"], "type": "string"},
            "items": {"type": "array", "items": {"type": "string"}},
        },
    }

    def _breaks(self, new: dict) -> list[str]:
        return output_contract.compare_outputs(_outputs(self.old), _outputs(new))

    def test_additions_and_narrowing_are_compatible(self):
        new = json.loads(json.dumps(self.old))
        new["required"].append("extra")
        new["properties"]["extra"] = {"type": "string"}
        new["properties"]["status"]["enum"] = ["done"]
        self.assertEqual(self._breaks(new), [])

    def test_returning_less_or_other_types_breaks(self):
        cases = {
            "output gm_x.count: no longer always returned": lambda n: n["required"].remove("count"),
            "output gm_x.count: may now be ['string']": lambda n: n["properties"]["count"].update(
                type=["integer", "string"]
            ),
            "output gm_x.status: may now return other values": lambda n: n["properties"]["status"]["enum"].append(
                "odd"
            ),
            "output gm_x.ok: no longer always true": lambda n: n["properties"].update(ok={"type": "boolean"}),
            "output gm_x.items[]: may now be ['null']": lambda n: n["properties"]["items"].update(
                items={"type": ["null", "string"]}
            ),
        }
        for expected, mutate in cases.items():
            new = json.loads(json.dumps(self.old))
            mutate(new)
            with self.subTest(expected=expected):
                self.assertIn(expected, self._breaks(new))


class TestAdvertised(unittest.TestCase):
    def test_lists_only_the_fields_always_returned_with_their_types(self):
        schema = {
            "type": "object",
            "required": ["ok", "items", "mode"],
            "properties": {
                "ok": {"const": True},
                "items": {"type": "array", "items": {"type": "object", "required": ["name"]}},
                "mode": {"anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}]},
                "extra": {"type": "integer"},
            },
        }
        listed = output_contract.advertised_schema("gm_x", _outputs(schema))
        self.assertEqual(listed["required"], ["result"])
        success, failure = listed["properties"]["result"]["anyOf"]
        self.assertEqual(
            success,
            {
                "type": "object",
                "required": ["ok", "items", "mode"],
                "properties": {
                    "ok": {"const": True},
                    "items": {"type": "array"},
                    "mode": {"anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}]},
                },
            },
        )
        self.assertEqual(failure["required"], ["ok", "error_code"])
        listed_tools = {"gm_x": listed}
        self.assertEqual(
            output_contract.listed_violations("gm_x", {"ok": True, "items": [{}], "mode": None}, listed_tools), []
        )
        self.assertEqual(
            output_contract.listed_violations("gm_x", {"ok": False, "error_code": "tool_failed"}, listed_tools), []
        )
        self.assertTrue(output_contract.listed_violations("gm_x", {"ok": True, "items": []}, listed_tools))

    def test_no_contract_requires_a_field_results_leave_out_by_default(self):
        from gms_mcp.server.results import HOST_ONLY_RESULT_KEYS

        def required(schema: dict, where: str):
            for name in schema.get("required", []):
                yield f"{where}.{name}", name
            for name, field in schema.get("properties", {}).items():
                yield from required(field, f"{where}.{name}")
            if isinstance(schema.get("items"), dict):
                yield from required(schema["items"], f"{where}[]")

        for tool, schema in output_contract.load_outputs()["tools"].items():
            for where, name in required(schema, tool):
                with self.subTest(field=where):
                    self.assertNotIn(name, HOST_ONLY_RESULT_KEYS)

    def test_every_tool_lists_its_output_schema(self):
        from gms_mcp.gamemaker_mcp_server import build_server
        from gms_mcp.server.tool_output_schemas import TOOL_OUTPUT_SCHEMAS

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "p.yyp").write_text('{"resources":[]}', encoding="utf-8")
            with patch.dict(os.environ, {"GM_PROJECT_ROOT": tmp, "GMS_MCP_TOOLSETS": "all"}):
                tools = asyncio.run(build_server().list_tools())
        self.assertEqual(len(tools), len(TOOL_OUTPUT_SCHEMAS))
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertEqual(tool.output_schema, TOOL_OUTPUT_SCHEMAS[tool.name])


class TestCommittedOutputs(unittest.TestCase):
    def test_every_registered_tool_has_exactly_one_output_contract(self):
        contract = json.loads(public_contract.CONTRACT_PATH.read_text(encoding="utf-8"))
        outputs = output_contract.load_outputs()
        self.assertEqual(public_contract.output_coverage_problems(contract, outputs), [])
        self.assertEqual(
            public_contract.output_coverage_problems(contract, {"tools": {**outputs["tools"], "gm_nope": {}}}),
            ["gm_nope: output contract for a tool that does not exist"],
        )
        self.assertEqual(output_contract.compare_outputs(outputs, outputs), [])

    def test_every_tool_promises_ok(self):
        for tool, schema in output_contract.load_outputs()["tools"].items():
            with self.subTest(tool=tool):
                self.assertIn("ok", schema.get("required", []))

    def test_server_hands_each_result_to_the_observer(self):
        from gms_mcp.gamemaker_mcp_server import build_server
        from gms_mcp.server import results

        seen: list[tuple[str, object]] = []
        previous = results.result_observer
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "p.yyp").write_text('{"resources":[]}', encoding="utf-8")
            with patch.dict(os.environ, {"GM_PROJECT_ROOT": tmp, "GMS_MCP_TOOLSETS": "core"}):
                server = build_server()
                results.result_observer = lambda tool, value: seen.append((tool, value))
                try:
                    asyncio.run(server.call_tool("gm_capabilities", {}))
                finally:
                    results.result_observer = previous
        self.assertEqual([tool for tool, _ in seen], ["gm_capabilities"])
        self.assertEqual(output_contract.violations("gm_capabilities", seen[0][1], output_contract.load_outputs()), [])

    def test_dashboard_failure_keeps_the_shared_failure_contract(self):
        from gms_mcp.gamemaker_mcp_server import build_server
        from gms_mcp.server.results import unwrap_call_tool_result

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "p.yyp").write_text('{"resources":[]}', encoding="utf-8")
            with (
                patch.dict(os.environ, {"GM_PROJECT_ROOT": tmp, "GMS_MCP_TOOLSETS": "core"}),
                patch(
                    "gms_helpers.introspection.get_project_stats", return_value={"error": "Could not load project file"}
                ),
            ):
                result = asyncio.run(build_server().call_tool("gm_project_dashboard", {}))
        value = unwrap_call_tool_result(result)
        self.assertEqual(value["error_code"], "tool_failed")
        self.assertEqual(output_contract.violations("gm_project_dashboard", value, output_contract.load_outputs()), [])


if __name__ == "__main__":
    unittest.main()
