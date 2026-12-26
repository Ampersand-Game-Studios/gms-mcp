"""Regression tests for the gms CLI faults the UX, flow, content and code maps scored Broken."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import threading
import time
from importlib.metadata import version as package_version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import gms, live_session  # noqa: E402
from gms_helpers.commands import event_commands, runner_commands  # noqa: E402
from gms_helpers.commands.runner_commands import handle_runner_compile, handle_runner_run  # noqa: E402
from gms_helpers.exceptions import ProjectNotFoundError  # noqa: E402
from gms_helpers.runner_output import is_runner_line  # noqa: E402
from gms_helpers.runner_support.execution import _follow_game_output  # noqa: E402


def _project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "TestProj.yyp").write_text(
        json.dumps({"$GMProject": "v1", "%Name": "TestProj", "name": "TestProj", "resources": [], "Folders": []}),
        encoding="utf-8",
    )
    return root


def _run_gms(argv: list[str], **env: str):
    out, err = io.StringIO(), io.StringIO()
    with (
        patch.object(sys, "argv", ["gms", *argv]),
        patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off", **env}, clear=False),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        try:
            result = gms.main()
        except SystemExit as exc:
            result = exc
    return result, out.getvalue(), err.getvalue()


# INST-02: every command's --version names the installed package version.


def test_gms_version_names_package_version():
    result, out, _ = _run_gms(["--version"])
    assert result is True
    assert out.strip() == f"gms {package_version('gms-mcp')}"


def test_gms_json_version_reports_package_version():
    _, out, _ = _run_gms(["--json", "--version"])
    payload = json.loads(out)
    assert payload["data"]["version"] == package_version("gms-mcp")
    assert "GMS Tools" not in out


def test_gms_mcp_and_init_version_flags(capsys):
    from gms_mcp import cli, install

    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"gms-mcp {package_version('gms-mcp')}"
    with pytest.raises(SystemExit) as exc:
        install.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"gms-mcp-init {package_version('gms-mcp')}"


# CLI-05, REFAC-04: an input mistake is one line; a bug keeps its traceback behind GMS_DEBUG=1.


def test_missing_file_is_one_line_without_traceback(tmp_path):
    project = _project(tmp_path / "game")
    missing = FileNotFoundError("PNG source not found: /nowhere/hero.png")
    with patch.object(gms, "_execute_project_command", side_effect=missing):
        result, out, err = _run_gms(["--project-root", str(project), "diagnostics"])
    assert result is False
    assert out.strip().splitlines()[-1] == "[ERROR] PNG source not found: /nowhere/hero.png"
    assert "Unexpected error" not in out
    assert "Traceback" not in out + err


def test_unexpected_error_hides_traceback_unless_debugging(tmp_path):
    project = _project(tmp_path / "game")
    with patch.object(gms, "_execute_project_command", side_effect=RuntimeError("boom")):
        _, out, err = _run_gms(["--project-root", str(project), "diagnostics"])
        assert "[ERROR] Unexpected error: boom" in out
        assert "GMS_DEBUG=1" in out
        assert "Traceback" not in out + err
        _, out, err = _run_gms(["--project-root", str(project), "diagnostics"], GMS_DEBUG="1")
        assert "Traceback" in err


# code FROND-01: the process exit code matches the --json envelope.


def test_ctrl_c_exits_130_like_its_envelope(tmp_path):
    project = _project(tmp_path / "game")
    with patch.object(gms, "_execute_project_command", side_effect=KeyboardInterrupt):
        result, out, _ = _run_gms(["--json", "--project-root", str(project), "diagnostics"])
    assert isinstance(result, SystemExit) and result.code == 130
    assert json.loads(out)["exit_code"] == 130


def test_non_project_gms_error_keeps_its_exit_code():
    error = ProjectNotFoundError("no project")
    with patch.object(gms, "_execute_project_command", side_effect=error):
        with pytest.raises(ProjectNotFoundError):
            with (
                patch.object(sys, "argv", ["gms", "--json", "skills", "list"]),
                patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}, clear=False),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                gms.main()
    assert json.loads(out.getvalue())["exit_code"] == ProjectNotFoundError.exit_code


# EVENT-03: event validate and fix say what they found.


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ({"orphaned_found": 0, "missing_found": 0}, "[OK] Events of o_player are valid."),
        ({"orphaned_found": 1, "missing_found": 2}, "[ERROR] o_player: 1 orphaned event file(s), 2 missing"),
    ],
)
def test_event_validate_reports_result(capsys, found, expected):
    args = argparse.Namespace(object="o_player", project_root=".")
    with (
        patch.object(event_commands, "_registered_object_yy", return_value=("o_player", Path("o.yy"), None)),
        patch.object(event_commands, "sync_object_events", return_value={**found, "orphaned_fixed": 0}),
    ):
        result = event_commands.handle_event_validate(args)
    assert expected in capsys.readouterr().out
    assert result.success is (found["orphaned_found"] + found["missing_found"] == 0)


def test_event_validate_prints_unknown_object(capsys):
    failure = event_commands.OperationResult.fail("Object 'o_nope' is not a registered object")
    args = argparse.Namespace(object="o_nope", project_root=".")
    with patch.object(event_commands, "_registered_object_yy", return_value=("o_nope", None, failure)):
        event_commands.handle_event_validate(args)
    assert "[ERROR] Object 'o_nope' is not a registered object" in capsys.readouterr().out


# BUILD-01: the CLI compile error names nothing only the MCP server has.


def test_cli_compile_error_does_not_point_at_mcp_tool(capsys):
    runner = MagicMock()
    runner.compile_project.return_value = False
    runner.last_failure_message = (
        "The compiler reported 2 errors. Fix them and build again. If the errors are in files you are not "
        "working on, run gm_snapshot_compile with isolate_paths (the base revision plus only your files)."
    )
    runner.last_compile_errors = ["scripts/a/a.gml:3 bad", "scripts/b/b.gml:9 bad"]
    runner.last_compile_error_locations = []
    args = argparse.Namespace(project_root=".", platform="macOS", runtime="VM", runtime_version=None)
    with patch.object(runner_commands, "GameMakerRunner", return_value=runner):
        result = handle_runner_compile(args)
    out = capsys.readouterr().out
    assert "[ERROR] The compiler reported 2 errors. Fix them and build again." in out
    assert "gm_snapshot_compile" not in out
    # MCP clients still get the full message, which names the tool they do have.
    assert "gm_snapshot_compile" in result.message


# BUILD-02: game output streams while the game runs; a stop or a failed start says why.


def test_game_output_streams_before_exit(tmp_path):
    log = tmp_path / "debug.txt"
    log.write_text("", encoding="utf-8")
    release = threading.Event()
    process = SimpleNamespace(returncode=0, wait=lambda: release.wait(5))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        follower = threading.Thread(
            target=lambda: results.append(_follow_game_output(process, lambda: log, is_runner_line, lambda: None))
        )
        results: list = []
        follower.start()
        with log.open("a", encoding="utf-8") as stream:
            stream.write("HELLO_WHILE_RUNNING\n")
        deadline = time.monotonic() + 5
        while "HELLO_WHILE_RUNNING" not in out.getvalue() and time.monotonic() < deadline:
            time.sleep(0.05)
        streamed_before_exit = "HELLO_WHILE_RUNNING" in out.getvalue()
        with log.open("a", encoding="utf-8") as stream:
            stream.write("LAST_LINE")
        release.set()
        follower.join(5)
    assert streamed_before_exit
    assert results == [(0, True)]
    assert out.getvalue().splitlines()[-1] == "LAST_LINE"


def test_lines_written_just_before_exit_are_read_from_the_archived_log(tmp_path):
    staging_log = tmp_path / "staging" / "debug.txt"
    staging_log.parent.mkdir()
    staging_log.write_text("EARLY_LINE\n", encoding="utf-8")
    archive = tmp_path / "run.log"
    current = {"path": staging_log}

    def exits_after_writing_a_last_line():
        deadline = time.monotonic() + 5
        while "EARLY_LINE" not in out.getvalue() and time.monotonic() < deadline:
            time.sleep(0.01)
        with staging_log.open("a", encoding="utf-8") as stream:
            stream.write("FINAL_ERROR\n")

    def archive_and_remove_staging():
        # What live-session cleanup does on exit: copy, repoint, then delete the staging copy.
        shutil.copyfile(staging_log, archive)
        current["path"] = archive
        shutil.rmtree(staging_log.parent)

    process = SimpleNamespace(returncode=1, wait=exits_after_writing_a_last_line)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = _follow_game_output(process, lambda: current["path"], is_runner_line, archive_and_remove_staging)
    assert result == (1, True)
    assert out.getvalue().splitlines() == ["EARLY_LINE", "FINAL_ERROR"]


def _macos_args(project: Path) -> argparse.Namespace:
    return argparse.Namespace(
        project_root=str(project),
        platform="macOS",
        runtime="VM",
        runtime_version=None,
        background=False,
        output_location="temp",
    )


def test_stopped_foreground_run_says_so_and_succeeds(tmp_path):
    project = _project(tmp_path / "game")
    managed = MagicMock(label="run", run_id="r1", debug_log=None)
    managed.process.returncode = -15
    out = io.StringIO()
    with (
        patch("gms_helpers.live_session.start", return_value={"running": True, "label": "run", "run_id": "r1"}),
        patch("gms_helpers.live_session.get_session", return_value=managed),
        patch("gms_helpers.live_session._cleanup"),
        contextlib.redirect_stdout(out),
    ):
        result = handle_runner_run(_macos_args(project))
    assert getattr(result, "success") is True
    assert "[OK] Game stopped." in out.getvalue()


def test_failed_foreground_start_prints_reason(tmp_path):
    project = _project(tmp_path / "game")
    out = io.StringIO()
    start_result = {"running": False, "status": "COMPILE_FAILED", "message": "The compiler reported 1 error."}
    with (
        patch("gms_helpers.live_session.start", return_value=start_result),
        contextlib.redirect_stdout(out),
    ):
        result = handle_runner_run(_macos_args(project))
    assert getattr(result, "success") is False
    assert "[ERROR] The compiler reported 1 error." in out.getvalue()


# BUILD-03: stop beside a foreground run says it stopped the game.


def test_stop_reports_stopped_when_starter_already_cleaned(tmp_path):
    persisted = SimpleNamespace(pid=4321, run_id="r1", to_dict=lambda: {"run_id": "r1"})
    sessions = iter([persisted, None])
    manager = MagicMock()
    manager.get_current_session.side_effect = lambda: next(sessions)
    runner = MagicMock()
    runner._snapshot_macos_processes.return_value = {4321: object()}
    runner._tracked_macos_helper_pids.side_effect = [({4321}, set()), (set(), set())]
    with (
        patch.object(live_session, "RunSessionManager", return_value=manager),
        patch.object(live_session, "_persisted_paths"),
        patch("gms_helpers.runner.GameMakerRunner", return_value=runner),
    ):
        result = live_session.stop_persisted(tmp_path, persisted)
    assert result["stopped"] is True
    assert result["message"] == "Owned game stopped."


# code FROND-01: repo-local launchers run Python with -P and never import a shadow module from cwd.


def test_repo_launchers_use_safe_path_flag_and_ignore_cwd_shadow_module(tmp_path):
    import subprocess

    repo_root = Path(__file__).resolve().parents[3]
    sh_launcher = repo_root / "cli" / "gms"
    bat_launcher = repo_root / "cli" / "gms.bat"

    sh_text = sh_launcher.read_text(encoding="utf-8")
    bat_text = bat_launcher.read_text(encoding="utf-8")
    assert "python3 -P -m gms_helpers.gms" in sh_text
    assert "${PYTHONPATH:+:$PYTHONPATH}" in sh_text
    assert "python -P -m gms_helpers.gms" in bat_text

    if sys.platform == "win32":
        return

    marker = tmp_path / "shadow_ran.txt"
    (tmp_path / "colorama.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned', encoding='utf-8')\n"
        "raise RuntimeError('cwd shadow module should not be imported')\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["GMS_MCP_TELEMETRY"] = "off"
    env["GMS_MCP_DISABLE_UPDATE_CHECK"] = "1"
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"

    proc = subprocess.run(
        ["sh", str(sh_launcher), "--version"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not marker.exists()
    assert proc.stdout.strip() == f"gms {package_version('gms-mcp')}"
