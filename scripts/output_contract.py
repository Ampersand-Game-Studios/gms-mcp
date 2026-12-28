#!/usr/bin/env python3
"""What each MCP tool promises to return, checked against real results.

``contracts/tool-outputs.json`` holds one JSON Schema per tool for a successful result, and one
shared schema for a failure (``ok: false`` with an ``error_code``). It is maintained by hand:
``--draft`` only adds a draft for a tool that has none, inferred from recorded results, and never
changes an existing entry. Fields may be added freely; a client may rely on every ``required``
field and on each field's types.

    uv run --frozen python3 scripts/output_contract.py --draft <results.jsonl or smoke report>...
    uv run --frozen python3 scripts/output_contract.py --validate <results.jsonl or smoke report>...

The test suite checks every tool result it sees against this file (``cli/tests/python/conftest.py``),
and ``scripts/public_contract.py --compare`` fails when a release returns less than it promised.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator

from gms_mcp.server.results import HOST_ONLY_RESULT_KEYS

REPO_ROOT = Path(__file__).resolve().parents[1]
OUTPUTS_PATH = REPO_ROOT / "contracts" / "tool-outputs.json"
OUTPUTS_REPO_PATH = "contracts/tool-outputs.json"
ADVERTISED_PATH = REPO_ROOT / "src" / "gms_mcp" / "server" / "tool_output_schemas.py"
ADVERTISED_REPO_PATH = "src/gms_mcp/server/tool_output_schemas.py"

FAILURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["ok", "error_code"],
    "properties": {
        "ok": {"const": False},
        "error_code": {"type": "string"},
        # A string, or (from helper OperationResult failures) an object with the message in it.
        "error": {
            "anyOf": [
                {"type": "string"},
                {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}}},
            ]
        },
        "hint": {"type": "string"},
    },
}

# Fields the server adds to some results of any tool, or (host-only ones) leaves out unless host
# diagnostics are on, as they are in tests: never required of one.
CONDITIONAL_FIELDS = (
    frozenset({"total_seconds", "update_available", "warnings", "hint", "note", "limited"}) | HOST_ONLY_RESULT_KEYS
)
_FIELD_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_MAX_NAMED_FIELDS = 40
_MIN_SAMPLES_TO_REQUIRE = 2


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


def is_failure(value: Any) -> bool:
    """A failed call, as opposed to a successful look at another call's failed run."""
    return isinstance(value, dict) and value.get("ok") is False and value.get("finished") is not True


def read_results(paths: Iterable[Path]) -> Iterator[tuple[str, Any]]:
    """(tool, result) pairs from recorded ``.jsonl`` files, folders of them, or smoke reports."""
    for path in paths:
        if path.is_dir():
            yield from read_results(sorted(path.glob("*.jsonl")))
        elif path.suffix == ".jsonl":
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    yield row["tool"], row["result"]
        else:
            for row in json.loads(path.read_text(encoding="utf-8"))["results"]:
                value = row["result"]
                if row.get("error") is not None:
                    continue
                # The smoke runner wraps a refusal it expected in its own envelope; the tool's result is inside.
                if isinstance(value, dict) and value.get("expected_refusal") is True:
                    value = value.get("result")
                yield row["tool"], value


# --------------------------------------------------------------------------------------------
# Drafting from samples
# --------------------------------------------------------------------------------------------


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _type_schema(types: set[str]) -> dict[str, Any]:
    if "number" in types:
        types = types - {"integer"}
    ordered = sorted(types)
    return {"type": ordered[0] if len(ordered) == 1 else ordered}


def _infer(samples: list[Any], depth: int) -> dict[str, Any]:
    types = {_json_type(sample) for sample in samples}
    # A field only ever seen empty says nothing about what it holds when it is not.
    schema = {} if types == {"null"} else _type_schema(types)
    objects = [sample for sample in samples if isinstance(sample, dict)]
    if objects and depth < 2:
        keys = set().union(*objects)
        if keys and len(keys) <= _MAX_NAMED_FIELDS and all(_FIELD_NAME.match(key) for key in keys):
            schema["properties"] = {
                key: _infer([obj[key] for obj in objects if key in obj], depth + 1) for key in sorted(keys)
            }
            if depth == 0:
                # One result cannot tell a field that is always there from one that happened to be.
                always = [key for key in sorted(keys) if all(key in obj for obj in objects)]
                required = [
                    key
                    for key in always
                    if key == "ok" or (len(objects) >= _MIN_SAMPLES_TO_REQUIRE and key not in CONDITIONAL_FIELDS)
                ]
                if required:
                    schema["required"] = required
    items = [item for sample in samples if isinstance(sample, list) for item in sample]
    if items and depth < 2:
        schema["items"] = _infer(items, depth + 1)
    return schema


def draft_schema(samples: list[Any]) -> dict[str, Any]:
    """A success schema promising what every sample had: each field's observed types, and the
    top-level fields present in all of them (except those any tool may leave out)."""
    schema = _infer(samples, 0)
    properties = schema.get("properties", {})
    if "ok" in properties:
        properties["ok"] = {"const": True} if all(s.get("ok") is True for s in samples) else {"type": "boolean"}
    return schema


# --------------------------------------------------------------------------------------------
# Validating
# --------------------------------------------------------------------------------------------


def load_outputs(path: Path | None = None) -> dict[str, Any]:
    return json.loads((OUTPUTS_PATH if path is None else path).read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def _validator(schema_json: str) -> Any:
    from jsonschema import Draft202012Validator

    return Draft202012Validator(json.loads(schema_json))


def violations(tool: str, value: Any, outputs: dict[str, Any]) -> list[str]:
    """Where ``value`` breaks ``tool``'s contract, or [] when it keeps it."""
    if is_failure(value):
        schema = outputs["failure"]
    elif tool in outputs["tools"]:
        schema = outputs["tools"][tool]
    else:
        return [f"{tool}: no output contract"]
    validator = _validator(json.dumps(schema, sort_keys=True))
    return [
        f"{tool}{''.join(f'.{part}' for part in error.absolute_path)}: {error.message[:200]}"
        for error in validator.iter_errors(value)
    ]


def listed_violations(tool: str, value: Any, listed: dict[str, dict[str, Any]]) -> list[str]:
    """Where ``value``, sent as ``{"result": value}``, breaks the output schema ``tool`` lists."""
    validator = _validator(json.dumps(listed[tool], sort_keys=True))
    return [f"{tool} (listed schema): {error.message[:200]}" for error in validator.iter_errors({"result": value})]


# --------------------------------------------------------------------------------------------
# Comparing releases
# --------------------------------------------------------------------------------------------


def _types(schema: dict[str, Any]) -> set[str] | None:
    if "const" in schema:
        return {_json_type(schema["const"])}
    kind = schema.get("type")
    if kind is None:
        return None
    found = set(kind) if isinstance(kind, list) else {kind}
    if "number" in found:
        found.add("integer")
    return found


def compare_output_schema(old: dict[str, Any], new: dict[str, Any], where: str) -> list[str]:
    """Breaks where ``new`` may return what ``old`` promised it never would."""
    breaks: list[str] = []
    old_types, new_types = _types(old), _types(new)
    if old_types is not None and (new_types is None or not new_types <= old_types):
        breaks.append(f"{where}: may now be {sorted((new_types or {'any'}) - old_types)}")
        return breaks
    if "const" in old and new.get("const", object()) != old["const"]:
        breaks.append(f"{where}: no longer always {json.dumps(old['const'])}")
    if "enum" in old and (
        "enum" not in new or not set(map(json.dumps, new["enum"])) <= set(map(json.dumps, old["enum"]))
    ):
        breaks.append(f"{where}: may now return other values")
    new_required = set(new.get("required", []))
    for name in old.get("required", []):
        if name not in new_required:
            breaks.append(f"{where}.{name}: no longer always returned")
    old_props, new_props = old.get("properties", {}), new.get("properties", {})
    for name in sorted(set(old_props) & set(new_props)):
        breaks.extend(compare_output_schema(old_props[name], new_props[name], f"{where}.{name}"))
    if "items" in old and "items" in new:
        breaks.extend(compare_output_schema(old["items"], new["items"], f"{where}[]"))
    return breaks


def compare_outputs(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    breaks = compare_output_schema(old["failure"], new["failure"], "failure")
    for tool, schema in old["tools"].items():
        if tool in new["tools"]:
            breaks.extend(compare_output_schema(schema, new["tools"][tool], f"output {tool}"))
    return sorted(breaks)


# --------------------------------------------------------------------------------------------
# Advertising
# --------------------------------------------------------------------------------------------

# The keywords a field keeps in the listed schema. Leaving a keyword out of a schema only lets it
# accept more, so a result that keeps a tool's contract always keeps what that tool lists.
_ADVERTISED_KEYWORDS = ("type", "const", "enum")


def _advertised_field(schema: dict[str, Any]) -> dict[str, Any]:
    if "anyOf" in schema:
        options: list[dict[str, Any]] = []
        for option in map(_advertised_field, schema["anyOf"]):
            if not option:
                return {}
            if option not in options:
                options.append(option)
        return options[0] if len(options) == 1 else {"anyOf": options}
    return {key: schema[key] for key in _ADVERTISED_KEYWORDS if key in schema}


def _advertised_result(schema: dict[str, Any]) -> dict[str, Any]:
    """The fields a result always has, with their types: what a client may rely on, at a fraction of the size."""
    required = list(schema.get("required", []))
    properties = schema.get("properties", {})
    out: dict[str, Any] = {key: schema[key] for key in _ADVERTISED_KEYWORDS if key in schema}
    if required:
        out["required"] = required
        out["properties"] = {name: _advertised_field(properties.get(name, {})) for name in required}
    return out


def advertised_schema(tool: str, outputs: dict[str, Any]) -> dict[str, Any]:
    """The output schema ``tool`` lists: its result, under ``result``, is a success or a failure.

    Clients check each structured result against it (Claude Code rejects one that does not match),
    so it is cut down from the contract, never added to.
    """
    result = {"anyOf": [_advertised_result(outputs["tools"][tool]), _advertised_result(outputs["failure"])]}
    return {"type": "object", "required": ["result"], "properties": {"result": result}}


def render_advertised(outputs: dict[str, Any]) -> str:
    lines = ",\n".join(
        f"{json.dumps(tool)}: {json.dumps(advertised_schema(tool, outputs), sort_keys=True, separators=(',', ':'))}"
        for tool in sorted(outputs["tools"])
    )
    return f'''"""The output schema each MCP tool lists. Generated from {OUTPUTS_REPO_PATH}: do not edit.

Regenerate with ``uv run --frozen python3 scripts/public_contract.py``.
"""

import json
from typing import Any

TOOL_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = json.loads(
    r"""{{
{lines}
}}"""
)
'''


# --------------------------------------------------------------------------------------------


def render(outputs: dict[str, Any]) -> str:
    return json.dumps(outputs, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--draft", nargs="+", type=Path, metavar="RESULTS", help="Add drafts for tools with none.")
    action.add_argument("--validate", nargs="+", type=Path, metavar="RESULTS", help="Check results against it.")
    args = parser.parse_args(argv)

    if args.draft:
        outputs = load_outputs() if OUTPUTS_PATH.exists() else {"failure": FAILURE_SCHEMA, "tools": {}}
        samples: dict[str, list[Any]] = {}
        for tool, value in read_results(args.draft):
            if isinstance(value, dict) and not is_failure(value):
                samples.setdefault(tool, []).append(value)
        added = sorted(tool for tool in samples if tool not in outputs["tools"])
        for tool in added:
            outputs["tools"][tool] = draft_schema(samples[tool])
        OUTPUTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUTPUTS_PATH.write_text(render(outputs), encoding="utf-8")
        print(f"drafted {len(added)} tool(s): {', '.join(added) or 'none'}")
        return 0

    outputs = load_outputs()
    from gms_mcp.server.tool_output_schemas import TOOL_OUTPUT_SCHEMAS

    problems = [
        problem
        for tool, value in read_results(args.validate)
        for problem in violations(tool, value, outputs)
        + (listed_violations(tool, value, TOOL_OUTPUT_SCHEMAS) if tool in TOOL_OUTPUT_SCHEMAS else [])
    ]
    for problem in problems:
        print(f"[VIOLATION] {problem}")
    if problems:
        return 1
    print("[OK] every result keeps its output contract and the output schema its tool lists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
