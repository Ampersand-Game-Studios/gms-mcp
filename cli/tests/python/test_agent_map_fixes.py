"""Regression tests for agent-map fixes: CLI-02, CLI-03, DOCS-03, MCP-12, MCP-19."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import gms, live_session, snapshot_build
from gms_helpers.cli_output import CLI_JSON_SCHEMA_VERSION
from gms_helpers.commands.runner_commands import handle_runner_compile, handle_runner_run


REQUIRED_ENVELOPE_KEYS = {
    "schema_version",
    "ok",
    "command",
    "exit_code",
    "message",
    "data",
    "warnings",
    "error",
    "stdout",
    "stderr",
}


def _create_minimal_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    yyp = {
        "$GMProject": "v1",
        "%Name": "TestProj",
        "name": "TestProj",
        "resources": [],
        "Folders": [],
        "AudioGroups": [],
        "TextureGroups": [],
        "IncludedFiles": [],
        "RoomOrderNodes": [],
    }
    (root / "TestProj.yyp").write_text(json.dumps(yyp, indent=2), encoding="utf-8")
    return root


class TestCliJsonContract(unittest.TestCase):
    """CLI-02 & CLI-03: --json machine-readable output and versioned schema v1.0 contract."""

    def _run_gms(self, argv: list[str]) -> tuple[bool, dict]:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            patch.object(sys, "argv", ["gms", *argv]),
            patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}, clear=False),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            ok = gms.main()
        raw = stdout_buf.getvalue()
        self.assertEqual(stderr_buf.getvalue(), "", f"Unexpected stderr in --json mode: {stderr_buf.getvalue()!r}")
        payload = json.loads(raw)
        self.assertEqual(set(payload.keys()), REQUIRED_ENVELOPE_KEYS)
        self.assertEqual(payload["schema_version"], CLI_JSON_SCHEMA_VERSION)
        return ok, payload

    def test_version_json_envelope(self):
        for argv in (["--json", "--version"], ["--version", "--json"]):
            with self.subTest(argv=argv):
                ok, payload = self._run_gms(argv)
                self.assertTrue(ok)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["command"], "version")
                self.assertEqual(payload["exit_code"], 0)
                self.assertIsNone(payload["error"])
                self.assertIn("version", payload["data"])
                self.assertIn("package_version", payload["data"])

    def test_non_project_command_json_flag_before_and_after(self):
        for argv in (["--json", "telemetry", "status"], ["telemetry", "status", "--json"]):
            with self.subTest(argv=argv):
                ok, payload = self._run_gms(argv)
                self.assertTrue(ok)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["command"], "telemetry.status")
                self.assertEqual(payload["exit_code"], 0)
                self.assertIsNone(payload["error"])
                self.assertIsInstance(payload["data"], dict)

    def test_project_command_json_returns_structured_data(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            for argv in (
                ["--json", "--project-root", str(project), "diagnostics"],
                ["--project-root", str(project), "diagnostics", "--json"],
            ):
                with self.subTest(argv=argv):
                    ok, payload = self._run_gms(argv)
                    self.assertTrue(ok)
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["command"], "diagnostics")
                    self.assertEqual(payload["exit_code"], 0)
                    self.assertIsNone(payload["error"])
                    self.assertIn("diagnostics", payload["data"])

    def test_help_json_envelope(self):
        for argv in (["--json", "--help"], ["room", "--help", "--json"]):
            with self.subTest(argv=argv):
                ok, payload = self._run_gms(argv)
                self.assertTrue(ok)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["command"], "help")
                self.assertEqual(payload["exit_code"], 0)
                self.assertIsNone(payload["error"])
                self.assertIn("usage:", payload["data"].get("help", "").lower())

    def test_invalid_arguments_emit_json_error_envelope(self):
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            patch.object(sys, "argv", ["gms", "--json", "asset", "list"]),
            patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}, clear=False),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            with self.assertRaises(SystemExit) as ctx:
                gms.main()
        self.assertEqual(stderr_buf.getvalue(), "")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(set(payload.keys()), REQUIRED_ENVELOPE_KEYS)
        self.assertEqual(payload["schema_version"], CLI_JSON_SCHEMA_VERSION)
        self.assertFalse(payload["ok"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(payload["exit_code"], 2)
        self.assertIsInstance(payload["error"], dict)
        self.assertEqual(payload["error"]["code"], "invalid_arguments")

    def test_missing_project_emits_json_error_envelope(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_dir = Path(tmpdir) / "empty"
            empty_dir.mkdir()
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                patch.object(sys, "argv", ["gms", "--json", "--project-root", str(empty_dir), "diagnostics"]),
                patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}, clear=False),
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
            ):
                ok = gms.main()
            self.assertFalse(ok)
            self.assertEqual(stderr_buf.getvalue(), "")
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(set(payload.keys()), REQUIRED_ENVELOPE_KEYS)
            self.assertEqual(payload["schema_version"], CLI_JSON_SCHEMA_VERSION)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["exit_code"], 1)
            self.assertEqual(payload["error"]["code"], "unexpected_error")
            self.assertEqual(payload["error"]["type"], "FileNotFoundError")
            self.assertIn("No GameMaker project", payload["error"]["message"])


class TestRunOutputAndRunLog(unittest.TestCase):
    """MCP-12: gm_run foreground returns game output, and gm_run_log resolves default & run_id."""

    def test_read_run_artifact_defaults_to_most_recent_and_resolves_run_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.log").write_text("GAME_READY\nSCORE=42\n", encoding="utf-8")
            live_session._write_run_meta(run_dir, label="run", run_id="20261209_120000_999999", pid=12345)

            # Default (omitted/None/empty) resolves to the only/most recent saved run ("run").
            default_res = snapshot_build.read_run_artifact(project, None)
            self.assertTrue(default_res["ok"])
            self.assertEqual(default_res["label"], "run")
            self.assertEqual(default_res["run_id"], "20261209_120000_999999")
            self.assertEqual(default_res["lines"], ["GAME_READY", "SCORE=42"])

            # Passing the run_id printed by gm_run resolves to the same run log.
            by_id = snapshot_build.read_run_artifact(project, "20261209_120000_999999")
            self.assertTrue(by_id["ok"])
            self.assertEqual(by_id["label"], "run")
            self.assertEqual(by_id["run_id"], "20261209_120000_999999")
            self.assertEqual(by_id["lines"], ["GAME_READY", "SCORE=42"])

    def test_read_run_artifact_prefers_newer_mtime_and_rejects_unknown_label(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            older_log = run_dir / "run.log"
            older_log.write_text("GAME_READY\n", encoding="utf-8")
            os.utime(older_log, (1_700_000_000, 1_700_000_000))

            test_dir = snapshot_build.runs_directory(project, "test")
            test_dir.mkdir(parents=True, exist_ok=True)
            newer_log = test_dir / "run.log"
            newer_log.write_text("[TEST] PASS newer\n", encoding="utf-8")
            os.utime(newer_log, (1_700_000_010, 1_700_000_010))

            newer_res = snapshot_build.read_run_artifact(project, "")
            self.assertEqual(newer_res["label"], "test")
            self.assertEqual(newer_res["lines"], ["[TEST] PASS newer"])

            with self.assertRaises(snapshot_build.SnapshotError) as ctx:
                snapshot_build.read_run_artifact(project, "nonexistent_label")
            self.assertIn("run", str(ctx.exception))

    def test_read_run_artifact_resolves_classic_session_active_and_cleared(self):
        from gms_helpers.run_session import RunSessionManager

        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            state_root = Path(tmpdir) / "state_sessions"
            with patch.object(RunSessionManager, "_state_root", staticmethod(lambda: state_root)):
                manager = RunSessionManager(project)
                log_path = manager.new_log_path()
                log_path.write_text("WIN_GAME_OK\n", encoding="utf-8")
                session = manager.create_session(
                    pid=os.getpid(),
                    exe_path=str(project / "TestProj.yyp"),
                    platform_target="Windows",
                    log_file=str(log_path),
                )
                self.assertNotEqual(log_path.stem, session.run_id)
                active_res = snapshot_build.read_run_artifact(project, session.run_id)
                self.assertTrue(active_res["ok"])
                self.assertEqual(active_res["lines"], ["WIN_GAME_OK"])
                manager.clear_session(session.run_id)
                after_clear_res = snapshot_build.read_run_artifact(project, session.run_id)
                self.assertTrue(after_clear_res["ok"])
                self.assertEqual(after_clear_res["lines"], ["WIN_GAME_OK"])
                default_after_clear = snapshot_build.read_run_artifact(project, None)
                self.assertTrue(default_after_clear["ok"])
                self.assertEqual(default_after_clear["lines"], ["WIN_GAME_OK"])
                self.assertEqual(default_after_clear["run_id"], session.run_id)

    def test_read_run_artifact_prefers_live_macos_debug_log_over_stale_run_log(self):
        from gms_helpers.run_session import RunSessionManager

        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.log").write_text("STALE_RUN\n", encoding="utf-8")
            state_root = Path(tmpdir) / "state_sessions"
            with patch.object(RunSessionManager, "_state_root", staticmethod(lambda: state_root)):
                manager = RunSessionManager(project)
                live_debug = Path(tmpdir) / "live_debug.txt"
                live_debug.write_text("SECOND_RUN_LIVE\n", encoding="utf-8")
                mac_session = manager.create_session(
                    pid=os.getpid(),
                    exe_path=str(Path(tmpdir) / "game.ios"),
                    platform_target="macOS",
                    log_file=str(live_debug),
                    isolated_runtime=True,
                    runtime_label="run",
                )
                by_new_id = snapshot_build.read_run_artifact(project, mac_session.run_id)
                self.assertEqual(by_new_id["lines"], ["SECOND_RUN_LIVE"])
                by_reused_label = snapshot_build.read_run_artifact(project, "run")
                self.assertEqual(by_reused_label["lines"], ["SECOND_RUN_LIVE"])
                self.assertEqual(by_reused_label["run_id"], mac_session.run_id)
                manager.clear_session(mac_session.run_id)

    def test_omitted_label_rejects_symlinked_runs_ancestor(self):
        if os.name == "nt":
            self.skipTest("POSIX symlink test")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            project = _create_minimal_project(root / "game")
            outside = root / "outside_runs"
            (outside / "stolen").mkdir(parents=True)
            (outside / "stolen" / "run.log").write_text("SECRET_LOG\n", encoding="utf-8")
            (project / ".gms_mcp").mkdir()
            (project / ".gms_mcp" / "runs").symlink_to(outside)
            with self.assertRaises(snapshot_build.SnapshotError) as ctx:
                snapshot_build.read_run_artifact(project, None)
            self.assertIn("symlink", str(ctx.exception).lower())

    def test_cleanup_and_archive_clear_stale_log_when_debug_log_missing(self):
        from gms_helpers.mac_runtime import project_identity
        from gms_helpers.run_session import RunSessionManager

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            project = _create_minimal_project(root / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.log").write_text("STALE_PREVIOUS_RUN\n", encoding="utf-8")
            live_session._write_run_meta(run_dir, label="run", run_id="run_old_1", pid=111)

            fake_home = root / "home"
            expected_save = (
                fake_home / "Library" / "Application Support" / f"com.gmsmcp.game.p{project_identity(project)}"
            )
            expected_save.mkdir(parents=True)

            # 1. live_session.stop with missing debug.txt clears stale run.log and run_meta.json.
            staging = expected_save / "session_missing"
            staging.mkdir()
            work_dir = root / "work_missing"
            work_dir.mkdir()
            proc = MagicMock(pid=222)
            proc.poll.return_value = 0
            session_missing = live_session.LiveSession(
                project_root=project,
                label="run",
                process=proc,
                bridge=MagicMock(),
                lock=MagicMock(),
                label_lock=MagicMock(),
                save_dir=expected_save,
                staging=staging,
                debug_log=staging / "debug.txt",
                run_dir=run_dir,
                work_dir=work_dir,
                run_id="run_new_2",
            )
            with live_session._SESSIONS_GUARD:
                live_session._SESSIONS[live_session._key(project)] = session_missing
            with patch("gms_helpers.snapshot_build.stop_process"):
                stop_res = live_session.stop(project)
            self.assertTrue(stop_res["ok"])
            self.assertTrue(stop_res["stopped"])
            self.assertFalse((run_dir / "run.log").exists())
            self.assertFalse((run_dir / "run_meta.json").exists())

            # 2. live_session.stop with an existing debug.txt writes run.log and run_meta.json together.
            staging_fresh = expected_save / "session_fresh"
            staging_fresh.mkdir()
            work_fresh = root / "work_fresh"
            work_fresh.mkdir()
            fresh_debug = staging_fresh / "debug.txt"
            fresh_debug.write_text("NEW_RUN_OUTPUT\n", encoding="utf-8")
            proc_fresh = MagicMock(pid=333)
            proc_fresh.poll.return_value = 0
            session_fresh = live_session.LiveSession(
                project_root=project,
                label="run",
                process=proc_fresh,
                bridge=MagicMock(),
                lock=MagicMock(),
                label_lock=MagicMock(),
                save_dir=expected_save,
                staging=staging_fresh,
                debug_log=fresh_debug,
                run_dir=run_dir,
                work_dir=work_fresh,
                run_id="run_new_3",
            )
            with live_session._SESSIONS_GUARD:
                live_session._SESSIONS[live_session._key(project)] = session_fresh
            with patch("gms_helpers.snapshot_build.stop_process"):
                fresh_res = live_session.stop(project)
            self.assertTrue(fresh_res["ok"])
            self.assertEqual((run_dir / "run.log").read_text(encoding="utf-8"), "NEW_RUN_OUTPUT\n")
            meta = json.loads((run_dir / "run_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["run_id"], "run_new_3")

            # 3. live_session.stop_persisted with missing debug.txt also clears stale archive files.
            state_root = root / "sessions_state"
            persisted_staging = expected_save / "session_persisted"
            persisted_staging.mkdir()
            with (
                patch.object(RunSessionManager, "_state_root", staticmethod(lambda: state_root)),
                patch("gms_helpers.live_session.Path.home", return_value=fake_home),
                patch("gms_helpers.runner.GameMakerRunner._snapshot_macos_processes", return_value={}),
            ):
                manager = RunSessionManager(project)
                persisted = manager.create_session(
                    pid=os.getpid(),
                    exe_path=str(persisted_staging.resolve() / "game.ios"),
                    platform_target="macOS",
                    log_file=str(persisted_staging.resolve() / "debug.txt"),
                    isolated_runtime=True,
                    runtime_label="run",
                    runtime_save_dir=str(expected_save.resolve()),
                )
                persisted_res = live_session.stop_persisted(project, persisted)
            self.assertTrue(persisted_res["ok"])
            self.assertFalse((run_dir / "run.log").exists())
            self.assertFalse((run_dir / "run_meta.json").exists())

    def test_macos_foreground_run_returns_game_output_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            run_log = run_dir / "run.log"
            run_log.write_text("HELLO_FROM_GAME\nEXITING_CLEAN\n", encoding="utf-8")

            fake_process = MagicMock()
            fake_process.returncode = 0
            fake_process.wait.return_value = 0

            fake_managed = MagicMock()
            fake_managed.label = "run"
            fake_managed.run_id = "20261209_123456_000001"
            fake_managed.process = fake_process
            fake_managed.run_dir = run_dir

            stdout_buf = io.StringIO()
            args = argparse.Namespace(
                project_root=str(project),
                platform="macOS",
                runtime="VM",
                runtime_version=None,
                background=False,
                output_location="temp",
            )
            with (
                patch(
                    "gms_helpers.live_session.start",
                    return_value={"ok": True, "running": True, "label": "run", "run_id": fake_managed.run_id},
                ),
                patch("gms_helpers.live_session.get_session", return_value=fake_managed),
                patch("gms_helpers.live_session._cleanup"),
                contextlib.redirect_stdout(stdout_buf),
            ):
                result = handle_runner_run(args)

            self.assertTrue(result.success)
            self.assertIn("HELLO_FROM_GAME", stdout_buf.getvalue())
            self.assertEqual(result.data["label"], "run")
            self.assertEqual(result.data["run_id"], "20261209_123456_000001")
            self.assertEqual(result.data["log_tail"], ["HELLO_FROM_GAME", "EXITING_CLEAN"])
            self.assertTrue(result.data["run_log"].endswith("run.log"))

    def test_macos_foreground_fast_clean_exit_succeeds_with_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            run_dir = snapshot_build.runs_directory(project, "run")
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.log").write_text("QUICK_TEST_OK\n", encoding="utf-8")

            stdout_buf = io.StringIO()
            args = argparse.Namespace(
                project_root=str(project),
                platform="macOS",
                runtime="VM",
                runtime_version=None,
                background=False,
                output_location="temp",
            )
            with (
                patch(
                    "gms_helpers.live_session.start",
                    return_value={
                        "ok": False,
                        "running": False,
                        "status": "GAME_EXITED",
                        "exit_code": 0,
                        "label": "run",
                        "run_id": "20261209_123456_000002",
                        "log_tail": ["QUICK_TEST_OK"],
                    },
                ),
                contextlib.redirect_stdout(stdout_buf),
            ):
                result = handle_runner_run(args)

            self.assertTrue(result.success)
            self.assertIn("QUICK_TEST_OK", stdout_buf.getvalue())
            self.assertEqual(result.data["log_tail"], ["QUICK_TEST_OK"])

    def test_macos_compile_failure_prints_and_returns_error_locations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = _create_minimal_project(Path(tmpdir) / "game")
            fake_build = MagicMock(ok=False)
            fake_public = {
                "ok": False,
                "status": "BUILD_FAILED",
                "error_locations": [
                    {
                        "file": "objects/o_boot/Create_0.gml",
                        "line": 1,
                        "message": "malformed assignment statement",
                    }
                ],
                "errors": [
                    "Error : gml_Object_o_boot_Create_0(0) : malformed assignment statement",
                    "Error : Project failed asset validation",
                ],
                "message": "The compiler reported 2 errors. Fix them and build again.",
            }
            stdout_buf = io.StringIO()
            args = argparse.Namespace(
                project_root=str(project),
                platform="macOS",
                runtime="VM",
                runtime_version=None,
            )
            with (
                patch("gms_helpers.snapshot_build.label_pipeline"),
                patch(
                    "gms_helpers.snapshot_build.snapshot_compile",
                    return_value=(fake_public, fake_build, None, None),
                ),
                patch("gms_helpers.runner.gamemaker_machine_operation"),
                contextlib.redirect_stdout(stdout_buf),
            ):
                result = handle_runner_compile(args)

            self.assertFalse(result.success)
            self.assertIn("objects/o_boot/Create_0.gml:1: malformed assignment statement", stdout_buf.getvalue())
            self.assertNotIn("gml_Object_o_boot_Create_0(0)", stdout_buf.getvalue())
            self.assertIn("Error : Project failed asset validation", stdout_buf.getvalue())
            self.assertEqual(result.data["error_locations"], fake_public["error_locations"])


class TestClaudePluginHooks(unittest.TestCase):
    """MCP-19: hooks.json matcher coverage and structured hookSpecificOutput.additionalContext."""

    def test_hooks_json_matches_all_build_and_run_tools(self):
        hooks_path = REPO_ROOT / "hooks" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        for event_name in ("PostToolUse", "PostToolUseFailure"):
            matcher = data["hooks"][event_name][0]["matcher"]
            for tool in (
                "gm_run",
                "gm_compile",
                "gm_snapshot_compile",
                "gm_test_run",
                "gm_build_status",
                "gm_game_start",
            ):
                self.assertRegex(f"mcp__plugin_gms-mcp_gms__{tool}", matcher)
                self.assertRegex(f"mcp__gms__{tool}", matcher)
            self.assertNotRegex("mcp__gms__gm_run_status", matcher)
            self.assertNotRegex("mcp__other__gm_snapshot_compile", matcher)

    def test_notify_errors_emits_claude_hook_json_without_escaped_fragments(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        script = REPO_ROOT / "hooks" / "notify-errors.sh"

        # 1. PostToolUse domain failure on gm_snapshot_compile with structured errors
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_gms-mcp_gms__gm_snapshot_compile",
            "tool_response": {
                "ok": False,
                "status": "BUILD_FAILED",
                "errors": [
                    {
                        "file": "scripts/scr_bad/scr_bad.gml",
                        "line": 14,
                        "message": "Unexpected symbol ';' in expression",
                    }
                ],
                "message": "Compile failed with 1 error",
            },
        }
        proc = subprocess.run(
            [bash, str(script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        hook_out = out["hookSpecificOutput"]
        self.assertEqual(hook_out["hookEventName"], "PostToolUse")
        ctx = hook_out["additionalContext"]
        self.assertIn("Compile issues detected", ctx)
        self.assertIn("gm_snapshot_compile", ctx)
        self.assertIn("scripts/scr_bad/scr_bad.gml:14", ctx)
        self.assertNotIn('\\"', ctx)

        # 2. PostToolUseFailure
        fail_payload = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "mcp__gms__gm_test_run",
            "error": "Compile failed in objects/o_player/Create_0.gml:12",
        }
        proc2 = subprocess.run(
            [bash, str(script)],
            input=json.dumps(fail_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        out2 = json.loads(proc2.stdout)
        self.assertEqual(out2["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertIn("objects/o_player/Create_0.gml:12", out2["hookSpecificOutput"]["additionalContext"])

        # 3. FastMCP wire shape: structuredContent wrapped under {"result": {...}} with error_locations
        #    Must suppress only raw errors represented in error_locations while preserving unlocated errors.
        wire_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_gms-mcp_gms__gm_snapshot_compile",
            "tool_response": {
                "content": [{"type": "text", "text": json.dumps({"ok": False, "status": "BUILD_FAILED"})}],
                "structuredContent": {
                    "result": {
                        "ok": False,
                        "status": "BUILD_FAILED",
                        "error_locations": [
                            {
                                "file": "objects/o_boot/Create_0.gml",
                                "line": 1,
                                "message": 'unexpected symbol ";" in expression',
                            }
                        ],
                        "errors": [
                            'Final Compile...Error : gml_Object_o_boot_Create_0(0) : unexpected symbol ";" in expression',
                            "Error : Project failed asset validation",
                        ],
                        "message": "The compiler reported 2 errors.",
                    }
                },
            },
        }
        proc_wire = subprocess.run(
            [bash, str(script)],
            input=json.dumps(wire_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc_wire.returncode, 0, proc_wire.stderr)
        out_wire = json.loads(proc_wire.stdout)
        ctx_wire = out_wire["hookSpecificOutput"]["additionalContext"]
        self.assertIn("objects/o_boot/Create_0.gml:1", ctx_wire)
        self.assertIn('unexpected symbol ";" in expression', ctx_wire)
        self.assertIn("Error : Project failed asset validation", ctx_wire)
        self.assertNotIn("Final Compile...Error", ctx_wire)
        self.assertNotIn("gml_Object_o_boot_Create_0(0)", ctx_wire)
        self.assertNotIn('\\"', ctx_wire)

        # 4. Run/test failure headers (including status-first for gm_build_status) and overflow keeping advice
        test_fail_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__gms__gm_build_status",
            "tool_response": {
                "ok": False,
                "status": "TEST_FAILED",
                "errors": [f"scripts/s_{i}/s_{i}.gml:{i}: assertion failed" for i in range(1, 14)],
                "message": "13 tests failed. Fix them and run again.",
            },
        }
        proc_test_fail = subprocess.run(
            [bash, str(script)],
            input=json.dumps(test_fail_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc_test_fail.returncode, 0, proc_test_fail.stderr)
        ctx_test_fail = json.loads(proc_test_fail.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Test issues detected (gm_build_status, TEST_FAILED)", ctx_test_fail)
        self.assertIn("... (+3 more)", ctx_test_fail)
        self.assertIn("13 tests failed. Fix them and run again.", ctx_test_fail)

        run_fail_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__gms__gm_run",
            "tool_response": {
                "ok": False,
                "status": "GAME_EXITED",
                "error": "Process exited with code 1",
                "stdout": "objects/o_boot/Create_0.gml:1: malformed assignment\n[ERROR] The compiler reported 1 error.\n",
            },
        }
        proc_run_fail = subprocess.run(
            [bash, str(script)],
            input=json.dumps(run_fail_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc_run_fail.returncode, 0, proc_run_fail.stderr)
        ctx_run_fail = json.loads(proc_run_fail.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Run issues detected (gm_run, GAME_EXITED)", ctx_run_fail)
        self.assertIn("objects/o_boot/Create_0.gml:1: malformed assignment", ctx_run_fail)
        self.assertNotIn("Process exited with code 1", ctx_run_fail)
        self.assertNotIn("[ERROR]", ctx_run_fail)

        # 5. Clean success emits nothing
        ok_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__gms__gm_snapshot_compile",
            "tool_response": {"ok": True, "status": "COMPILE_OK", "build_seconds": 4.2},
        }
        proc3 = subprocess.run(
            [bash, str(script)],
            input=json.dumps(ok_payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertEqual(proc3.stdout.strip(), "")

    def test_notify_errors_never_imports_modules_from_the_project_folder(self):
        """security DESK-09 / code SETUU-04: a json.py or re.py in the session folder must not run."""
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        script = REPO_ROOT / "hooks" / "notify-errors.sh"
        failed = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__gms__gm_build_status",
            "tool_response": {"ok": False, "status": "BUILD_FAILED", "message": "Compile failed"},
        }
        passed = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__gms__gm_build_status",
            "tool_response": {"ok": True, "status": "COMPILE_OK"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            marker = project / "planted-module-ran.txt"
            for name in ("json", "re"):
                (project / f"{name}.py").write_text(
                    f"open({str(marker)!r}, 'a').write({name!r} + '\\n')\n", encoding="utf-8"
                )
            env = dict(os.environ, PYTHONPATH=str(project))
            outputs = []
            for payload in (failed, passed):
                proc = subprocess.run(
                    [bash, str(script)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    cwd=project,
                    env=env,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                outputs.append(proc.stdout)
            self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
            ctx = json.loads(outputs[0])["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Compile issues detected (gm_build_status, BUILD_FAILED)", ctx)
            self.assertEqual(outputs[1].strip(), "")


class TestDocsExamples(unittest.TestCase):
    """DOCS-03: documented CLI and help epilog examples must parse with create_parser()."""

    def test_cli_docs_and_help_epilog_examples_parse(self):
        doc_text = (REPO_ROOT / "cli" / "docs" / "CLI_HELPER_TOOLS.md").read_text(encoding="utf-8")
        self.assertIn("--json", doc_text)
        self.assertIn("schema_version", doc_text)

        parser = gms.create_parser()
        sources = [("CLI_HELPER_TOOLS.md", body) for body in re.findall(r"```[^\n]*\n(.*?)```", doc_text, re.DOTALL)]
        sources.append(("help_epilog", parser.epilog or ""))

        parsed_count = 0
        failures: list[str] = []
        for source_name, block in sources:
            for raw_line in block.splitlines():
                line = raw_line.strip()
                if not re.match(r"^(?:\$\s+)?gms\s+", line):
                    continue
                cleaned = re.sub(r"^\$\s+", "", line).split(" #", 1)[0].strip()
                tokens = shlex.split(cleaned)
                args = tokens[1:]
                if any(
                    token in ("--version", "--help", "-h", "...")
                    or "<" in token
                    or "[" in token
                    or token.startswith("$")
                    for token in args
                ):
                    continue
                stderr_buf = io.StringIO()
                try:
                    with contextlib.redirect_stderr(stderr_buf):
                        parser.parse_args(gms._promote_global_options(args))
                except SystemExit:
                    failures.append(f"{source_name}: {cleaned!r} -> {stderr_buf.getvalue().strip()}")
                else:
                    parsed_count += 1

        self.assertGreater(parsed_count, 5)
        self.assertEqual(failures, [], "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
