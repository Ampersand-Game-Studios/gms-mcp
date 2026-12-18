"""Every failure gets the most specific error family, read from exception classes and returned codes only."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gms_helpers import gms as gms_module
from gms_helpers.exceptions import AssetExistsError, ProjectNotFoundError, RuntimeNotFoundError
from gms_helpers.results import OperationResult, RunnerResult
from gms_mcp.server.project import ProjectAccessError
from gms_mcp.server.validation import invalid_arguments_result
from gms_mcp.telemetry import EVENT_ERROR_FAMILIES, classify_error_family, classify_returned_failure

SECRET = "/Users/someone/Secret Game/objects/o_player"


@pytest.mark.parametrize(
    ("exc", "family"),
    [
        (FileNotFoundError(SECRET), "not_found"),
        (ModuleNotFoundError("mcp"), "missing_dependency"),
        (PermissionError(SECRET), "permission"),
        (subprocess.TimeoutExpired(["igor"], 5), "timeout"),
        (TimeoutError(), "timeout"),
        (ConnectionResetError(), "network"),
        (urllib.error.URLError("offline"), "network"),
        (ValueError("bad"), "validation"),
        (json.JSONDecodeError("bad", "{", 0), "validation"),
        (AssetExistsError("o_player"), "validation"),
        (ProjectNotFoundError(SECRET), "not_found"),
        (RuntimeNotFoundError("2026.1"), "not_found"),
        (ProjectAccessError("outside"), "project_access"),
        (KeyboardInterrupt(), "cancelled"),
        (asyncio.CancelledError(), "cancelled"),
        (SystemExit(2), "system_exit"),
        (KeyError("x"), "runtime"),
    ],
)
def test_exceptions_are_classified_by_class(exc, family):
    assert classify_error_family(exc) == family


def test_exception_messages_never_choose_the_family():
    # The old classifier read "not found" or "network" out of the message.
    assert classify_error_family(RuntimeError(f"Network error: {SECRET} not found")) == "runtime"
    assert classify_error_family(f"{SECRET} not found, permission denied, timed out") is None


@pytest.mark.parametrize(
    ("value", "family"),
    [
        (invalid_arguments_result("gm_create_object", ["object_name: required"]), "validation"),
        ({"ok": False, "error": "denied", "error_type": "ProjectAccessError"}, "project_access"),
        ({"ok": False, "error": "x", "error_type": "TransactionValidationError"}, "validation"),
        ({"ok": False, "error": "x", "error_type": "InternalToolError"}, "unexpected"),
        ({"ok": False, "error": "x", "error_type": "FileNotFoundError"}, "not_found"),
        ({"ok": False, "error_code": "function_not_found", "suggestions": []}, "not_found"),
        (OperationResult.fail("gone", code="room_not_found"), "not_found"),
        (OperationResult.fail("no", code="safe_delete_blocked"), "validation"),
        (OperationResult.fail("no", code="texture_group_invalid_patch"), "validation"),
        (OperationResult.fail("no", code="asset_has_dependencies"), "validation"),
        (OperationResult.fail("no", code="unexpected_error"), "unexpected"),
        (OperationResult.fail("boom", code="compile_exception", error_type="PermissionError"), "permission"),
        ({"ok": False, "timed_out": True, "error": "Process timed out"}, "timeout"),
        ({"ok": False, "exit_code": 2, "error": "usage"}, "validation"),
        # A dispatched run carries the handler's own result inside.
        (
            {"ok": False, "exit_code": 1, "result": OperationResult.fail("x", code="object_not_found").to_dict()},
            "not_found",
        ),
    ],
)
def test_returned_failures_are_classified_by_their_codes(value, family):
    assert classify_returned_failure(value) == family


def test_compile_errors_in_the_game_are_told_apart_from_build_faults():
    game_code = RunnerResult(
        success=False,
        message="The compiler reported 1 error.",
        error={"code": "compile_failed", "type": "runner_error"},
        exit_code=1,
        data={"errors": ["scr_bad.gml:2: malformed assignment"], "error_locations": [{"file": "x", "line": 2}]},
    )
    assert classify_returned_failure(game_code) == "compile_error"

    toolchain = RunnerResult(
        success=False,
        message="Igor not found",
        error={"code": "compile_failed", "type": "runner_error"},
        exit_code=1,
    )
    assert classify_returned_failure(toolchain) == "runtime"


def test_a_failure_without_a_code_is_runtime_not_unexpected():
    assert classify_returned_failure({"ok": False, "error": f"Asset '{SECRET}' not found"}) == "runtime"
    assert classify_returned_failure(False) == "runtime"
    assert classify_returned_failure(None) == "runtime"


def test_a_timeout_or_cancellation_seen_while_running_wins():
    value = OperationResult.fail("x", code="room_not_found")
    assert classify_returned_failure(value, "timeout") == "timeout"
    assert classify_returned_failure(value, "cancelled") == "cancelled"
    assert classify_returned_failure({"ok": False}, "network") == "network"


def test_every_family_produced_is_in_the_closed_schema():
    produced = {
        classify_returned_failure(value)
        for value in (
            {"ok": False},
            {"ok": False, "timed_out": True},
            {"ok": False, "error_type": "InternalToolError"},
            {"ok": False, "error_type": "ProjectAccessError"},
            {"ok": False, "error_code": "cancelled"},
            {"ok": False, "error_code": "network_unreachable"},
            {"ok": False, "error_code": "permission_denied"},
            {"ok": False, "error_type": "ModuleNotFoundError"},
            {"ok": False, "data": {"error_locations": [1]}},
        )
    }
    assert produced <= set(EVENT_ERROR_FAMILIES)
    assert "compile_error" in produced


def _cli_events(argv: list[str], monkeypatch) -> list[dict]:
    events: list[dict] = []
    monkeypatch.setattr(gms_module, "_queue_cli_event", lambda **event: events.append(event))
    monkeypatch.setattr(sys, "argv", ["gms", *argv])
    try:
        gms_module.main()
    except SystemExit:
        pass
    return events


def test_cli_help_for_a_misspelled_command_is_a_validation_error(monkeypatch, capsys):
    events = _cli_events(["run", "launch", "--help"], monkeypatch)
    capsys.readouterr()
    assert [(e["tool_name"], e["result"], e["error_family"]) for e in events] == [("help", "error", "validation")]


def test_cli_returned_failure_records_its_family(monkeypatch, tmp_path, capsys):
    failure = OperationResult.fail("not found", code="function_not_found")
    with patch.object(gms_module, "_execute_project_command", return_value=failure):
        events = _cli_events(["doc", "lookup", "no_such_function"], monkeypatch)
    capsys.readouterr()
    assert [(e["tool_name"], e["result"], e.get("error_family")) for e in events] == [
        ("doc.lookup", "error", "not_found")
    ]


def test_mcp_tool_returned_failure_records_its_family(monkeypatch, tmp_path):
    from gms_helpers.synthetic_project import create_synthetic_project
    from gms_mcp import gamemaker_mcp_server as server

    create_synthetic_project(tmp_path, project_name="FamilyProject", ide_version="2026.1.1.34")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "all")
    events: list[dict] = []
    monkeypatch.setattr(server, "_record_mcp_event", lambda **event: events.append(event))
    not_found = {"ok": False, "error": "Function 'x' not found", "error_code": "function_not_found"}
    with patch("gms_helpers.gml_docs.lookup", return_value=not_found):
        asyncio.run(server.build_server().call_tool("gm_doc_lookup", {"function_name": "x"}))
    assert [(e["tool_name"], e["result"], e["error_family"]) for e in events] == [
        ("gm_doc_lookup", "error", "not_found")
    ]
