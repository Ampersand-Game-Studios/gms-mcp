from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts import public_contract


def _arg(schema: dict[str, Any], *, required: bool = False, listed: bool = True) -> dict[str, Any]:
    return {"listed": listed, "required": required, "schema": schema}


def _base() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "mcp_tools": {
            "gm_example": {
                "toolset": "core",
                "hints": {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True},
                "arguments": {
                    "name": _arg({"type": "string"}, required=True),
                    "mode": _arg({"enum": ["fast", "full"], "type": "string", "default": "fast"}),
                    "limit": _arg({"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None}),
                    "tags": _arg({"type": "array", "items": {"type": "string"}, "default": []}),
                },
            }
        },
        "cli": {
            "gms run": {
                "options": {
                    "--platform": {"required": False, "takes_value": True, "choices": ["linux", "mac"]},
                    "--quiet": {"required": False, "takes_value": False},
                },
                "positionals": [{"name": "target", "nargs": "?", "required": False, "takes_value": True}],
            }
        },
    }


class TestCompare(unittest.TestCase):
    def _breaks(self, mutate) -> list[str]:
        new = copy.deepcopy(_base())
        mutate(new)
        return public_contract.compare(_base(), new)

    def test_identical_contracts_have_no_breaks(self):
        self.assertEqual(public_contract.compare(_base(), _base()), [])

    def test_additions_and_widening_are_compatible(self):
        def widen(c):
            tool = c["mcp_tools"]["gm_example"]
            tool["arguments"]["mode"]["schema"]["enum"].append("deep")
            tool["arguments"]["extra"] = _arg({"type": "boolean", "default": False})
            tool["arguments"]["limit"]["schema"] = {"anyOf": [{"type": "number"}, {"type": "null"}], "default": 5}
            tool["arguments"]["name"]["required"] = False
            c["mcp_tools"]["gm_new"] = copy.deepcopy(tool)
            c["cli"]["gms run"]["options"]["--platform"]["choices"].append("windows")
            c["cli"]["gms run"]["options"]["--verbose"] = {"required": False, "takes_value": False}
            c["cli"]["gms new"] = {"options": {}, "positionals": []}

        self.assertEqual(self._breaks(widen), [])

    def test_tool_and_argument_breaks(self):
        cases = {
            "tool gm_example: removed": lambda c: c["mcp_tools"].pop("gm_example"),
            "tool gm_example.mode: removed": lambda c: c["mcp_tools"]["gm_example"]["arguments"].pop("mode"),
            "tool gm_example.mode: now required": lambda c: c["mcp_tools"]["gm_example"]["arguments"]["mode"].update(
                required=True
            ),
            "tool gm_example.force: added as required": lambda c: c["mcp_tools"]["gm_example"]["arguments"].update(
                force=_arg({"type": "boolean"}, required=True)
            ),
            'tool gm_example.mode: no longer accepts "full"': lambda c: c["mcp_tools"]["gm_example"]["arguments"][
                "mode"
            ]["schema"].update(enum=["fast"]),
            "tool gm_example.limit: type ['integer', 'null'] -> ['integer']": lambda c: c["mcp_tools"]["gm_example"][
                "arguments"
            ]["limit"].update(schema={"type": "integer"}),
            "tool gm_example.tags[]: type ['string'] -> ['integer']": lambda c: c["mcp_tools"]["gm_example"][
                "arguments"
            ]["tags"]["schema"].update(items={"type": "integer"}),
            "tool gm_example.limit: maximum none -> 10": lambda c: c["mcp_tools"]["gm_example"]["arguments"]["limit"][
                "schema"
            ]["anyOf"][0].update(maximum=10),
            "tool gm_example: moved from toolset core to assets": lambda c: c["mcp_tools"]["gm_example"].update(
                toolset="assets"
            ),
            "tool gm_example: no longer read-only": lambda c: c["mcp_tools"]["gm_example"]["hints"].update(
                read_only_hint=False
            ),
            "tool gm_example: now destructive": lambda c: c["mcp_tools"]["gm_example"]["hints"].update(
                destructive_hint=True
            ),
        }
        for expected, mutate in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, self._breaks(mutate))

    def test_cli_breaks(self):
        cases = {
            "cli gms run: removed": lambda c: c["cli"].pop("gms run"),
            "cli gms run --quiet: removed": lambda c: c["cli"]["gms run"]["options"].pop("--quiet"),
            "cli gms run --quiet: now required": lambda c: c["cli"]["gms run"]["options"]["--quiet"].update(
                required=True
            ),
            "cli gms run --quiet: now takes value": lambda c: c["cli"]["gms run"]["options"]["--quiet"].update(
                takes_value=True
            ),
            "cli gms run --platform: no longer accepts mac": lambda c: c["cli"]["gms run"]["options"][
                "--platform"
            ].update(choices=["linux"]),
            "cli gms run: positional arguments changed": lambda c: c["cli"]["gms run"]["positionals"].append(
                {"name": "extra", "nargs": "None", "required": True, "takes_value": True}
            ),
        }
        for expected, mutate in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, self._breaks(mutate))

    def test_nested_object_property_rules(self):
        old = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}
        self.assertEqual(public_contract.compare_schema(old, {**old, "properties": {}}, "x"), ["x.a: removed"])
        self.assertEqual(
            public_contract.compare_schema(old, {**old, "required": ["a"]}, "x"),
            ["x.a: now required"],
        )
        open_old = {"type": "object", "properties": {"a": {"type": "string"}}}
        self.assertEqual(public_contract.compare_schema(open_old, {"type": "object"}, "x"), [])


class TestAcceptedBreaks(unittest.TestCase):
    def test_only_unlisted_breaks_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accepted.json"
            path.write_text(json.dumps([{"break": "tool gm_old: removed", "reason": "replaced by gm_new"}]))
            accepted = public_contract.load_accepted_breaks(path)
        self.assertEqual(
            public_contract.unaccepted(["tool gm_old: removed", "tool gm_x.y: removed"], accepted),
            ["tool gm_x.y: removed"],
        )
        self.assertEqual(public_contract.load_accepted_breaks(Path(tmp) / "missing.json"), {})

    def test_compare_command_fails_on_unaccepted_break(self):
        current = _base()
        baseline = copy.deepcopy(current)
        baseline["mcp_tools"]["gm_gone"] = copy.deepcopy(current["mcp_tools"]["gm_example"])
        with tempfile.TemporaryDirectory() as tmp:
            contract = Path(tmp) / "public-surface.json"
            contract.write_text(json.dumps(current))
            accepted = Path(tmp) / "accepted.json"
            with (
                patch.object(public_contract, "CONTRACT_PATH", contract),
                patch.object(public_contract, "ACCEPTED_BREAKS_PATH", accepted),
                patch.object(public_contract, "_contract_at", return_value=baseline),
                patch.object(public_contract, "_outputs_at", return_value=None),
            ):
                self.assertEqual(public_contract.main(["--compare", "origin/main"]), 1)
                accepted.write_text(json.dumps([{"break": "tool gm_gone: removed", "reason": "test"}]))
                self.assertEqual(public_contract.main(["--compare", "origin/main"]), 0)

    def test_compare_passes_when_baseline_has_no_contract(self):
        with patch.object(public_contract, "_contract_at", return_value=None):
            self.assertEqual(public_contract.main(["--compare", "origin/main"]), 0)


class TestCommittedContract(unittest.TestCase):
    def test_committed_contract_matches_the_code(self):
        committed = public_contract.CONTRACT_PATH.read_text(encoding="utf-8")
        self.assertEqual(
            committed,
            public_contract.render(public_contract.build_contract()),
            "contracts/public-surface.json is stale: run uv run --frozen python3 scripts/public_contract.py",
        )

    def test_committed_contract_has_no_breaks_against_itself_and_covers_every_toolset(self):
        contract = json.loads(public_contract.CONTRACT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(public_contract.compare(contract, contract), [])
        from gms_mcp.server.register_all import optional_toolsets

        self.assertEqual(
            {tool["toolset"] for tool in contract["mcp_tools"].values()},
            {"core", *optional_toolsets()},
        )
        self.assertIn("gms", contract["cli"])


if __name__ == "__main__":
    unittest.main()
