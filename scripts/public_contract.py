#!/usr/bin/env python3
"""Record the public surface (MCP tools and the ``gms`` CLI) and refuse unannounced breaking changes.

``contracts/public-surface.json`` holds every MCP tool with its toolset, safety hints and the
arguments a call is validated against (hidden ones included, since clients may still send them),
and every ``gms`` command with its options. It is generated, never edited by hand:

    uv run --frozen python3 scripts/public_contract.py            # rewrite it after a change
    uv run --frozen python3 scripts/public_contract.py --check    # fail when it is stale
    uv run --frozen python3 scripts/public_contract.py --compare origin/main

``--compare`` reads the contract at a Git ref (the last release is ``main``) and fails on any
breaking change not listed in ``contracts/accepted-breaks.json``. Additions never break.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for _path in (SRC_ROOT, REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from scripts import output_contract  # noqa: E402

CONTRACT_PATH = REPO_ROOT / "contracts" / "public-surface.json"
ACCEPTED_BREAKS_PATH = REPO_ROOT / "contracts" / "accepted-breaks.json"
CONTRACT_REPO_PATH = "contracts/public-surface.json"
ACCEPTED_BREAKS_REPO_PATH = "contracts/accepted-breaks.json"
SCHEMA_VERSION = 1

# Keys that describe a value without constraining what a call may send.
_DESCRIPTIVE_KEYS = frozenset({"title", "description", "examples"})


# --------------------------------------------------------------------------------------------
# Building the contract
# --------------------------------------------------------------------------------------------


def _normalize_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {key: _normalize_schema(value) for key, value in node.items() if key not in _DESCRIPTIVE_KEYS}


def _resolve_refs(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_resolve_refs(item, defs) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        target = defs.get(ref.removeprefix("#/$defs/"), {})
        merged = {**target, **{key: value for key, value in node.items() if key != "$ref"}}
        return _resolve_refs(merged, defs)
    return {key: _resolve_refs(value, defs) for key, value in node.items() if key != "$defs"}


def _tool_entry(tool: Any, *, toolset: str) -> dict[str, Any]:
    accepted = tool.fn_metadata.arg_model.model_json_schema()
    accepted = _normalize_schema(_resolve_refs(accepted, accepted.get("$defs", {})))
    listed = set((tool.parameters or {}).get("properties", {}))
    required = set(accepted.get("required", []))
    arguments = {
        name: {"listed": name in listed, "required": name in required, "schema": schema}
        for name, schema in sorted(accepted.get("properties", {}).items())
    }
    hints = tool.annotations.model_dump(exclude_none=True) if tool.annotations else {}
    return {
        "toolset": toolset,
        "hints": {key: hints[key] for key in sorted(hints) if key.endswith("_hint")},
        "arguments": arguments,
    }


def _tools_for(toolsets: str) -> dict[str, Any]:
    from gms_mcp.gamemaker_mcp_server import build_server

    saved = {key: os.environ.get(key) for key in ("GMS_MCP_TOOLSETS", "GM_PROJECT_ROOT")}
    with tempfile.TemporaryDirectory(prefix="gms-mcp-contract-") as temp_dir:
        (Path(temp_dir) / "contract.yyp").write_text('{"resources":[]}', encoding="utf-8")
        os.environ["GMS_MCP_TOOLSETS"] = toolsets
        os.environ["GM_PROJECT_ROOT"] = temp_dir
        try:
            return {tool.name: tool for tool in build_server()._tool_manager.list_tools()}
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def build_mcp_contract() -> dict[str, Any]:
    from gms_mcp.server.register_all import optional_toolsets

    core = _tools_for("core")
    tools = {name: _tool_entry(tool, toolset="core") for name, tool in core.items()}
    for toolset in optional_toolsets():
        for name, tool in _tools_for(toolset).items():
            if name not in core:
                tools[name] = _tool_entry(tool, toolset=toolset)
    return dict(sorted(tools.items()))


def _cli_commands(parser: argparse.ArgumentParser, path: str, out: dict[str, Any]) -> None:
    options: dict[str, Any] = {}
    positionals: list[dict[str, Any]] = []
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in sorted(action.choices.items()):
                _cli_commands(sub, f"{path} {name}", out)
            continue
        entry: dict[str, Any] = {"required": bool(action.required), "takes_value": action.nargs != 0}
        if action.choices is not None:
            entry["choices"] = sorted(str(choice) for choice in action.choices)
        if action.option_strings:
            for flag in action.option_strings:
                options[flag] = entry
        else:
            positionals.append({"name": action.dest, "nargs": str(action.nargs), **entry})
    out[path] = {"options": dict(sorted(options.items())), "positionals": positionals}


def build_cli_contract() -> dict[str, Any]:
    from gms_helpers.gms import create_parser

    commands: dict[str, Any] = {}
    _cli_commands(create_parser(), "gms", commands)
    return dict(sorted(commands.items()))


def build_contract() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "mcp_tools": build_mcp_contract(), "cli": build_cli_contract()}


def render(contract: dict[str, Any]) -> str:
    return json.dumps(contract, indent=2, sort_keys=True) + "\n"


# --------------------------------------------------------------------------------------------
# Comparing two contracts
# --------------------------------------------------------------------------------------------


def _types(schema: dict[str, Any]) -> set[str] | None:
    """The JSON types a schema accepts, or None when it accepts any."""
    if "anyOf" in schema or "oneOf" in schema:
        found: set[str] = set()
        for option in schema.get("anyOf", []) + schema.get("oneOf", []):
            option_types = _types(option)
            if option_types is None:
                return None
            found |= option_types
        return found
    kind = schema.get("type")
    if kind is None:
        return None
    found = set(kind) if isinstance(kind, list) else {kind}
    if "number" in found:
        found.add("integer")
    return found


def _enum_values(schema: dict[str, Any]) -> set[str] | None:
    values: set[str] = set()
    options = schema.get("anyOf", []) + schema.get("oneOf", []) or [schema]
    for option in options:
        if "enum" in option:
            values |= {json.dumps(value) for value in option["enum"]}
        elif "const" in option:
            values.add(json.dumps(option["const"]))
        elif option.get("type") != "null":
            return None
    return values


def compare_schema(old: dict[str, Any], new: dict[str, Any], where: str) -> list[str]:
    """Breaks where ``new`` refuses a value ``old`` accepted, as ``<where>: <what>`` strings."""
    breaks: list[str] = []
    old_types, new_types = _types(old), _types(new)
    if new_types is not None and (old_types is None or not old_types <= new_types):
        breaks.append(f"{where}: type {sorted(old_types or ['any'])} -> {sorted(new_types)}")
        return breaks
    old_enum, new_enum = _enum_values(old), _enum_values(new)
    if new_enum is not None and (old_enum is None or not old_enum <= new_enum):
        lost = sorted(old_enum - new_enum) if old_enum is not None else ["any"]
        breaks.append(f"{where}: no longer accepts {', '.join(lost)}")
    for bound, tighter in (("minimum", max), ("maximum", min), ("minLength", max), ("maxLength", min)):
        if bound in new and (bound not in old or tighter(old[bound], new[bound]) != old[bound]):
            breaks.append(f"{where}: {bound} {old.get(bound, 'none')} -> {new[bound]}")
    if "pattern" in new and new.get("pattern") != old.get("pattern"):
        breaks.append(f"{where}: pattern changed")
    if "anyOf" in old and "anyOf" in new:
        old_options = {frozenset(_types(option) or ()): option for option in old["anyOf"]}
        for option in new["anyOf"]:
            matched = old_options.get(frozenset(_types(option) or ()))
            if matched is not None and option != matched:
                breaks.extend(compare_schema(matched, option, where))
    old_props, new_props = old.get("properties", {}), new.get("properties", {})
    if old_props or new_props:
        old_required, new_required = set(old.get("required", [])), set(new.get("required", []))
        for name, old_prop in old_props.items():
            if name not in new_props:
                if new.get("additionalProperties") is False:
                    breaks.append(f"{where}.{name}: removed")
            else:
                breaks.extend(compare_schema(old_prop, new_props[name], f"{where}.{name}"))
        for name in sorted(new_required - old_required):
            breaks.append(f"{where}.{name}: now required")
    if "items" in old and "items" in new:
        breaks.extend(compare_schema(old["items"], new["items"], f"{where}[]"))
    elif "items" in new and old.get("type") == "array":
        breaks.extend(compare_schema({}, new["items"], f"{where}[]"))
    return breaks


def _compare_tools(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    breaks: list[str] = []
    for name, old_tool in old.items():
        new_tool = new.get(name)
        if new_tool is None:
            breaks.append(f"tool {name}: removed")
            continue
        if old_tool["toolset"] != new_tool["toolset"]:
            breaks.append(f"tool {name}: moved from toolset {old_tool['toolset']} to {new_tool['toolset']}")
        old_hints, new_hints = old_tool["hints"], new_tool["hints"]
        if old_hints.get("read_only_hint") and not new_hints.get("read_only_hint"):
            breaks.append(f"tool {name}: no longer read-only")
        if old_hints.get("destructive_hint") is False and new_hints.get("destructive_hint") is not False:
            breaks.append(f"tool {name}: now destructive")
        old_args, new_args = old_tool["arguments"], new_tool["arguments"]
        for arg, old_arg in old_args.items():
            new_arg = new_args.get(arg)
            if new_arg is None:
                breaks.append(f"tool {name}.{arg}: removed")
                continue
            if new_arg["required"] and not old_arg["required"]:
                breaks.append(f"tool {name}.{arg}: now required")
            breaks.extend(compare_schema(old_arg["schema"], new_arg["schema"], f"tool {name}.{arg}"))
        for arg in sorted(set(new_args) - set(old_args)):
            if new_args[arg]["required"]:
                breaks.append(f"tool {name}.{arg}: added as required")
    return breaks


def _compare_cli(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    breaks: list[str] = []
    for command, old_cmd in old.items():
        new_cmd = new.get(command)
        if new_cmd is None:
            breaks.append(f"cli {command}: removed")
            continue
        for flag, old_opt in old_cmd["options"].items():
            new_opt = new_cmd["options"].get(flag)
            if new_opt is None:
                breaks.append(f"cli {command} {flag}: removed")
                continue
            if new_opt["required"] and not old_opt["required"]:
                breaks.append(f"cli {command} {flag}: now required")
            if new_opt["takes_value"] != old_opt["takes_value"]:
                breaks.append(f"cli {command} {flag}: now {'takes' if new_opt['takes_value'] else 'takes no'} value")
            lost = set(old_opt.get("choices", [])) - set(new_opt.get("choices", old_opt.get("choices", [])))
            if "choices" in new_opt and ("choices" not in old_opt or lost):
                breaks.append(f"cli {command} {flag}: no longer accepts {', '.join(sorted(lost)) or 'any value'}")
        old_pos, new_pos = old_cmd["positionals"], new_cmd["positionals"]
        old_shape = [(p["nargs"], p["required"]) for p in old_pos]
        new_shape = [(p["nargs"], p["required"]) for p in new_pos]
        if new_shape[: len(old_shape)] != old_shape or any(required for _, required in new_shape[len(old_shape) :]):
            breaks.append(f"cli {command}: positional arguments changed")
        else:
            for old_p, new_p in zip(old_pos, new_pos):
                lost = set(old_p.get("choices", [])) - set(new_p.get("choices", old_p.get("choices", [])))
                if "choices" in new_p and ("choices" not in old_p or lost):
                    breaks.append(f"cli {command} <{old_p['name']}>: no longer accepts {', '.join(sorted(lost))}")
    return breaks


def compare(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Every breaking change from ``old`` to ``new``, sorted."""
    return sorted(_compare_tools(old["mcp_tools"], new["mcp_tools"]) + _compare_cli(old["cli"], new["cli"]))


def load_accepted_breaks(path: Path | None = None) -> dict[str, str]:
    path = ACCEPTED_BREAKS_PATH if path is None else path
    if not path.exists():
        return {}
    entries = json.loads(path.read_text(encoding="utf-8"))
    return {entry["break"]: entry["reason"] for entry in entries}


def unaccepted(breaks: Iterable[str], accepted: dict[str, str]) -> list[str]:
    return [item for item in breaks if item not in accepted]


def _file_at(ref: str, repo_path: str) -> dict[str, Any] | None:
    result = subprocess.run(
        ["git", "show", f"{ref}:{repo_path}"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        if "does not exist" in result.stderr or "exists on disk, but not in" in result.stderr:
            return None
        raise SystemExit(f"cannot read {repo_path} at {ref}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def _contract_at(ref: str) -> dict[str, Any] | None:
    return _file_at(ref, CONTRACT_REPO_PATH)


def _outputs_at(ref: str) -> dict[str, Any] | None:
    return _file_at(ref, output_contract.OUTPUTS_REPO_PATH)


def output_coverage_problems(contract: dict[str, Any], outputs: dict[str, Any]) -> list[str]:
    """Tools registered without an output contract, and output contracts for tools that do not exist."""
    tools, described = set(contract["mcp_tools"]), set(outputs["tools"])
    return [f"{name}: no output contract" for name in sorted(tools - described)] + [
        f"{name}: output contract for a tool that does not exist" for name in sorted(described - tools)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="Fail when the committed contract is stale.")
    parser.add_argument("--compare", metavar="REF", help="Fail on unaccepted breaking changes since REF.")
    args = parser.parse_args(argv)

    if args.compare:
        baseline = _contract_at(args.compare)
        if baseline is None:
            print(f"[OK] {args.compare} has no {CONTRACT_REPO_PATH} yet; nothing to compare.")
            return 0
        current = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        breaks = compare(baseline, current)
        baseline_outputs = _outputs_at(args.compare)
        if baseline_outputs is not None:
            breaks = sorted(breaks + output_contract.compare_outputs(baseline_outputs, output_contract.load_outputs()))
        accepted = load_accepted_breaks()
        for item in breaks:
            print(f"[{'ACCEPTED' if item in accepted else 'BREAK'}] {item}")
        missing = unaccepted(breaks, accepted)
        if missing:
            print(
                f"{len(missing)} breaking change(s) since {args.compare}. Restore compatibility, or list each in "
                f"{ACCEPTED_BREAKS_REPO_PATH} with a reason and note it in CHANGELOG.md.",
                file=sys.stderr,
            )
            return 1
        print(f"[OK] no unaccepted breaking changes since {args.compare}.")
        return 0

    contract = build_contract()
    outputs = output_contract.load_outputs()
    generated = {
        CONTRACT_PATH: (CONTRACT_REPO_PATH, render(contract)),
        output_contract.ADVERTISED_PATH: (
            output_contract.ADVERTISED_REPO_PATH,
            output_contract.render_advertised(outputs),
        ),
    }
    if args.check:
        for path, (repo_path, rendered) in generated.items():
            current_text = path.read_text(encoding="utf-8") if path.exists() else ""
            if current_text != rendered:
                parser.exit(1, f"{repo_path} is stale: run uv run --frozen python3 scripts/public_contract.py\n")
        problems = output_coverage_problems(contract, outputs)
        if problems:
            parser.exit(1, "".join(f"{output_contract.OUTPUTS_REPO_PATH}: {problem}\n" for problem in problems))
        print(f"[OK] {CONTRACT_REPO_PATH} and {output_contract.ADVERTISED_REPO_PATH} match the code.")
        return 0
    for path, (repo_path, rendered) in generated.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        print(f"wrote {repo_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
