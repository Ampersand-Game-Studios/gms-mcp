#!/usr/bin/env python3
"""Additional coverage tests for runner.py to drive the module above 95%."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from gms_helpers.runner import GameMakerRunner
from gms_helpers.runner_support.macos import MacOSProcess


class TestRunner95Coverage(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temp_dir.name)
        (self.project_root / "TestGame.yyp").write_text('{"resources": []}', encoding="utf-8")
        self.runner = GameMakerRunner(self.project_root)
        self._igor_idle_patch = patch.object(GameMakerRunner, "_wait_for_igor_idle")
        self._igor_idle_patch.start()
        self.addCleanup(self._igor_idle_patch.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_prefabs_and_license_discovery_per_platform(self):
        fake_home = self.project_root / "fake-home"
        fake_home.mkdir()

        # Windows: absent prefabs and absent licence return None cleanly.
        with (
            patch("gms_helpers.runner_support.discovery.platform.system", return_value="Windows"),
            patch("gms_helpers.runner_support.discovery.Path.home", return_value=fake_home),
            patch.dict(os.environ, {"PROGRAMDATA": str(fake_home / "ProgramData"), "USERNAME": "tester"}, clear=True),
        ):
            self.assertIsNone(self.runner.get_prefabs_path())
            self.assertIsNone(self.runner.find_license_file())

            win_prefabs = fake_home / "ProgramData" / "GameMakerStudio2" / "Prefabs"
            win_prefabs.mkdir(parents=True)
            self.assertEqual(self.runner.get_prefabs_path(), win_prefabs)

            win_license_dir = fake_home / "AppData" / "Roaming" / "GameMakerStudio2"
            win_license_dir.mkdir(parents=True)
            win_license = win_license_dir / "license.plist"
            win_license.write_text("<plist/>", encoding="utf-8")
            self.assertEqual(self.runner.find_license_file(), win_license)

        # Linux: direct licence and prefabs under ~/.config/GameMakerStudio2.
        linux_home = self.project_root / "linux-home"
        with (
            patch("gms_helpers.runner_support.discovery.platform.system", return_value="Linux"),
            patch("gms_helpers.runner_support.discovery.Path.home", return_value=linux_home),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertIsNone(self.runner.get_prefabs_path())
            self.assertIsNone(self.runner.find_license_file())

            base_dir = linux_home / ".config" / "GameMakerStudio2"
            prefabs_dir = base_dir / "Prefabs"
            prefabs_dir.mkdir(parents=True)
            direct_license = base_dir / "license.plist"
            direct_license.write_text("<plist/>", encoding="utf-8")
            self.assertEqual(self.runner.get_prefabs_path(), prefabs_dir)
            self.assertEqual(self.runner.find_license_file(), direct_license)

        # macOS: direct licence under ~/Library/Application Support/GameMakerStudio2.
        mac_home = self.project_root / "mac-home"
        mac_base = mac_home / "Library" / "Application Support" / "GameMakerStudio2"
        mac_base.mkdir(parents=True)
        mac_license = mac_base / "licence.plist"
        mac_license.write_text("<plist/>", encoding="utf-8")
        with (
            patch("gms_helpers.runner_support.discovery.platform.system", return_value="Darwin"),
            patch("gms_helpers.runner_support.discovery.Path.home", return_value=mac_home),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(self.runner.find_license_file(), mac_license)

    def test_stop_game_outcomes(self):
        # 1. No active session reports cleanly that nothing is running.
        with patch.object(self.runner._session_manager, "get_current_session", return_value=None):
            no_game = self.runner.stop_game()
        self.assertTrue(no_game["ok"])
        self.assertFalse(no_game["stopped"])
        self.assertIn("nothing to stop", no_game["message"])

        # 2. Classic macOS session stopped cleanly clears persisted session.
        runner_command = "/tmp/YoYo Runner.app/Contents/MacOS/Mac_Runner -game /tmp/game.ios"
        tail_command = "tail -F /tmp/debug.log"
        mac_session = SimpleNamespace(
            run_id="run-10",
            pid=10,
            exe_path="/tmp/game.ios",
            log_file="/tmp/debug.log",
            platform_target="macOS",
            runtime_type="VM",
            isolated_runtime=False,
            macos_runner_commands={"10": runner_command},
            macos_tail_commands={"20": tail_command},
            macos_runner_starts={"10": "start-10"},
            macos_tail_starts={"20": "start-20"},
        )
        processes = {
            10: MacOSProcess(10, 1, runner_command, "start-10"),
            20: MacOSProcess(20, 1, tail_command, "start-20"),
        }

        def _clock(step: float = 2.0):
            now = {"t": 0.0}

            def _next():
                val = now["t"]
                now["t"] += step
                return val

            return _next

        with (
            patch.object(self.runner._session_manager, "get_current_session", return_value=mac_session),
            patch.object(self.runner, "_snapshot_macos_processes", side_effect=[processes, {}, {}]),
            patch.object(self.runner, "_stop_platform_process", return_value=True),
            patch.object(self.runner._session_manager, "is_process_alive", return_value=False),
            patch.object(self.runner._session_manager, "clear_session") as mock_clear,
            patch("gms_helpers.runner_support.macos.time.monotonic", side_effect=_clock(1.0)),
            patch("gms_helpers.runner_support.macos.time.sleep"),
        ):
            stopped = self.runner.stop_game()
        self.assertTrue(stopped["ok"])
        mock_clear.assert_called_once()

        # 3. Classic macOS session that ignores termination reports failure.
        with (
            patch.object(self.runner._session_manager, "get_current_session", return_value=mac_session),
            patch.object(self.runner, "_snapshot_macos_processes", return_value=processes),
            patch.object(self.runner, "_stop_platform_process", return_value=False),
            patch.object(self.runner._session_manager, "is_process_alive", return_value=True),
            patch("gms_helpers.runner_support.macos.os.kill", side_effect=RuntimeError("blocked")),
            patch.object(self.runner._session_manager, "clear_session"),
            patch("gms_helpers.runner_support.macos.time.monotonic", side_effect=_clock(6.0)),
            patch("gms_helpers.runner_support.macos.time.sleep"),
        ):
            stuck = self.runner.stop_game()
        self.assertFalse(stuck["ok"])
        self.assertIn("still alive", stuck["message"])

        # 4. Classic macOS session stopped via manual helper termination succeeds.
        call_counter = {"count": 0}

        def cleanup_alive(_pid):
            call_counter["count"] += 1
            return call_counter["count"] <= 3

        with (
            patch.object(self.runner._session_manager, "get_current_session", return_value=mac_session),
            patch.object(self.runner, "_snapshot_macos_processes", side_effect=[processes, {}, {}]),
            patch.object(self.runner, "_stop_platform_process", return_value=False),
            patch.object(self.runner._session_manager, "is_process_alive", side_effect=cleanup_alive),
            patch("gms_helpers.runner_support.macos.os.kill", side_effect=ProcessLookupError()),
            patch.object(self.runner._session_manager, "clear_session"),
            patch("gms_helpers.runner_support.macos.time.monotonic", side_effect=_clock(6.0)),
            patch("gms_helpers.runner_support.macos.time.sleep"),
        ):
            manual = self.runner.stop_game()
        self.assertTrue(manual["ok"])
        self.assertIn("manual cleanup", manual["message"])

        # 5. Local tracked process that times out after terminate() escalates to kill().
        local_process = MagicMock()
        local_process.poll.return_value = None
        local_process.wait.side_effect = subprocess.TimeoutExpired(cmd="igor", timeout=3)
        self.runner.game_process = local_process
        with (
            patch.object(self.runner._session_manager, "get_current_session", return_value=None),
            patch.object(self.runner._session_manager, "stop_game", return_value={"ok": True}),
        ):
            result = self.runner.stop_game()
        self.assertTrue(result["ok"])
        local_process.terminate.assert_called_once()
        local_process.kill.assert_called_once()
        self.assertIsNone(self.runner.game_process)

    def test_compile_project_remaining_paths(self):
        from gms_helpers.snapshot_build import BuildResult

        work = self.project_root / "snapshot-work"
        work.mkdir()
        with patch(
            "gms_helpers.snapshot_build.snapshot_compile",
            return_value=(
                {"ok": False, "message": "compile failed"},
                BuildResult(False, "BUILD_FAILED"),
                work,
                None,
            ),
        ):
            self.assertFalse(self.runner.compile_project(platform_target="macOS"))
        self.assertEqual(self.runner.last_failure_message, "compile failed")
        self.assertFalse(work.exists())
        with patch("gms_helpers.snapshot_build.snapshot_compile", side_effect=RuntimeError("build error")):
            self.assertFalse(self.runner.compile_project(platform_target="macOS"))
        self.assertIn("build error", self.runner.last_failure_message)
        with patch.object(self.runner, "_build_platform_action_command", side_effect=RuntimeError("boom")):
            self.assertFalse(self.runner.compile_project(platform_target="Windows"))

    def test_ide_temp_run_remaining_paths(self):
        temp_root = self.project_root / "tmp"
        session = SimpleNamespace(run_id="run-1")

        launch_path = temp_root / "TestGame.exe"
        launch_path.parent.mkdir(parents=True, exist_ok=True)
        launch_path.write_text("bin")
        with patch.object(self.runner, "run_project_direct", return_value={"ok": True}) as owned:
            self.assertTrue(self.runner._run_project_ide_temp_approach(platform_target="macOS", background=True)["ok"])
        owned.assert_called_once_with("macOS", "VM", True, "temp")

        failed_package = MagicMock()
        failed_package.returncode = 2
        failed_package.wait.return_value = 2
        ide_dir = temp_root / "GameMakerStudio2" / "TestGame"
        ide_dir.mkdir(parents=True, exist_ok=True)
        (ide_dir / "artifact.txt").write_text("artifact", encoding="utf-8")
        with patch.object(self.runner, "find_project_file", return_value=self.project_root / "TestGame.yyp"):
            with patch.object(self.runner, "_system_temp_root", return_value=temp_root):
                with patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "PackageZip"]):
                    with patch.object(self.runner, "_run_igor_command", return_value=failed_package):
                        with patch.object(self.runner, "_stream_igor_output", return_value=["bad"]):
                            with patch.object(self.runner, "_find_launch_target", return_value=None):
                                self.assertFalse(self.runner._run_project_ide_temp_approach(platform_target="Windows"))

        ok_package = MagicMock()
        ok_package.returncode = 0
        ok_package.wait.return_value = 0
        fg_game = MagicMock()
        fg_game.pid = 88
        fg_game.returncode = 5
        fg_game.wait.return_value = 5
        with patch.object(self.runner, "find_project_file", return_value=self.project_root / "TestGame.yyp"):
            with patch.object(self.runner, "_system_temp_root", return_value=temp_root):
                with patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "PackageZip"]):
                    with patch.object(self.runner, "_run_igor_command", return_value=ok_package):
                        with patch.object(self.runner, "_stream_igor_output", return_value=[]):
                            with patch.object(self.runner, "_find_launch_target", return_value=launch_path):
                                with patch.object(self.runner, "_start_game_process", return_value=fg_game):
                                    with patch.object(
                                        self.runner._session_manager, "create_session", return_value=session
                                    ):
                                        with patch.object(self.runner._session_manager, "clear_session"):
                                            self.assertFalse(
                                                self.runner._run_project_ide_temp_approach(
                                                    platform_target="Windows", background=False
                                                )
                                            )

        with patch.object(self.runner, "_run_igor_command", side_effect=RuntimeError("explode")):
            with patch.object(self.runner, "find_project_file", return_value=self.project_root / "TestGame.yyp"):
                with patch.object(self.runner, "_system_temp_root", return_value=temp_root):
                    with patch.object(
                        self.runner, "_build_platform_action_command", return_value=["igor", "PackageZip"]
                    ):
                        self.assertFalse(self.runner._run_project_ide_temp_approach(platform_target="Windows"))

    def test_classic_run_and_stop_game_remaining_paths(self):
        temp_root = self.project_root / "tmp"

        with patch.object(
            self.runner, "run_project_direct", return_value={"ok": False, "message": "owned failure"}
        ) as owned:
            result = self.runner._run_project_classic_approach(platform_target="macOS", background=True)
        self.assertFalse(result["ok"])
        owned.assert_called_once_with("macOS", "VM", True, "project")

        fg_process = MagicMock()
        fg_process.pid = 444
        fg_process.stdout = iter(["error line\n", "warning line\n", "compile line\n", "plain line\n"])
        fg_process.returncode = 4
        fg_process.wait.return_value = 4
        with patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "Run"]):
            with patch.object(self.runner, "find_project_file", return_value=self.project_root / "TestGame.yyp"):
                with patch.object(self.runner, "_run_igor_command", return_value=fg_process):
                    with patch.object(
                        self.runner._session_manager, "create_session", return_value=SimpleNamespace(run_id="run-2")
                    ):
                        with patch.object(self.runner._session_manager, "clear_session"):
                            self.assertFalse(
                                self.runner._run_project_classic_approach(platform_target="Windows", background=False)
                            )

        with patch.object(self.runner, "_run_igor_command", side_effect=RuntimeError("bad run")):
            with patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "Run"]):
                self.assertFalse(self.runner._run_project_classic_approach(platform_target="Windows", background=False))

        with patch.object(self.runner, "_run_project_classic_approach", return_value=True) as mock_classic:
            self.assertTrue(self.runner.run_project_direct(platform_target="Windows", output_location="project"))
        mock_classic.assert_called_once()

        local_process = MagicMock()
        local_process.poll.return_value = None
        local_process.wait.side_effect = subprocess.TimeoutExpired(cmd="igor", timeout=3)
        self.runner.game_process = local_process
        with patch.object(self.runner._session_manager, "get_current_session", return_value=None):
            with patch.object(self.runner._session_manager, "stop_game", return_value={"ok": True}):
                result = self.runner.stop_game()
        self.assertTrue(result["ok"])
        local_process.terminate.assert_called_once()
        local_process.kill.assert_called_once()


class TestStoppedWindowsRunIsNotAFailure(unittest.TestCase):
    """taskkill ends a Windows game with code 1, the same as a crash."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temp_dir.name)
        (self.project_root / "TestGame.yyp").write_text("{}", encoding="utf-8")
        self.runner = GameMakerRunner(self.project_root)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _ide_temp_run(self, stopped: bool) -> object:
        temp_root = self.project_root / "tmp"
        output_dir = temp_root / "builds" / "TestGame"
        launch_path = output_dir / "TestGame.exe"
        launch_path.parent.mkdir(parents=True, exist_ok=True)
        launch_path.write_text("bin")
        package = MagicMock(returncode=0)
        package.wait.return_value = 0
        game = MagicMock(pid=88, returncode=1)
        game.wait.return_value = 1
        manager = self.runner._session_manager
        with (
            patch.object(self.runner, "find_project_file", return_value=self.project_root / "TestGame.yyp"),
            patch.object(self.runner, "_system_temp_root", return_value=temp_root),
            patch.object(self.runner, "_igor_output_dir", return_value=output_dir),
            patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "PackageZip"]),
            patch.object(self.runner, "_run_igor_command", return_value=package),
            patch.object(self.runner, "_stream_igor_output", return_value=[]),
            patch.object(self.runner, "_find_launch_target", return_value=launch_path),
            patch.object(self.runner, "_artifact_is_fresh", return_value=True),
            patch.object(self.runner, "_start_game_process", return_value=game),
            patch.object(manager, "create_session", return_value=SimpleNamespace(run_id="run-1")),
            patch.object(manager, "consume_stop_request", return_value=stopped) as consume,
            patch.object(manager, "clear_session"),
        ):
            result = self.runner._run_project_ide_temp_approach(platform_target="Windows", background=False)
        consume.assert_called_once_with("run-1")
        return result

    def _classic_run(self, stopped: bool) -> object:
        game = MagicMock(pid=444, returncode=1)
        game.wait.return_value = 1
        manager = self.runner._session_manager
        with (
            patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "Run"]),
            patch.object(self.runner, "_run_igor_command", return_value=game),
            patch.object(self.runner, "_stream_igor_output", return_value=[]),
            patch.object(manager, "create_session", return_value=SimpleNamespace(run_id="run-2")),
            patch.object(manager, "consume_stop_request", return_value=stopped),
            patch.object(manager, "clear_session"),
        ):
            return self.runner._run_project_classic_approach(platform_target="Windows", background=False)

    def test_stopped_run_succeeds(self):
        self.assertIs(self._ide_temp_run(stopped=True), True)
        self.assertIs(self._classic_run(stopped=True), True)

    def test_crashed_run_still_fails(self):
        self.assertIs(self._ide_temp_run(stopped=False), False)
        self.assertIs(self._classic_run(stopped=False), False)

    def test_crashed_ide_temp_run_reports_its_exit_code(self):
        self.assertIs(self._ide_temp_run(stopped=False), False)
        self.assertIn("exited with code 1", self.runner.last_failure_message)
        self.assertIn("gm_run_stop", self.runner.last_failure_message)


class TestRunnerSafetyFixes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.project_root = Path(self.temp_dir.name)
        (self.project_root / "TestGame.yyp").write_text('{"resources": []}', encoding="utf-8")
        self.runner = GameMakerRunner(self.project_root)
        for name in ("_wait_for_igor_idle",):
            patcher = patch.object(GameMakerRunner, name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _game(self, pid=os.getpid()):
        game = MagicMock()
        game.pid = pid
        game.wait.side_effect = lambda *a, **k: None
        return game

    def test_project_lease_refuses_a_second_run_of_the_same_project(self):
        from gms_helpers.mac_runtime import project_run_lock

        held = project_run_lock(self.project_root)
        held.acquire()
        self.addCleanup(held.release)
        with (
            patch("gms_helpers.runner_support.execution._PROJECT_LEASE_TIMEOUT_SECONDS", 0.0),
            patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "Run"]),
            patch.object(self.runner, "_run_igor_command") as launch,
        ):
            self.assertFalse(self.runner._run_project_classic_approach("Windows", background=True))
        launch.assert_not_called()
        self.assertIn("lock", self.runner.last_failure_message)

    def test_background_classic_run_logs_igor_output_and_keeps_its_lease(self):
        from gms_helpers.mac_runtime import project_run_lock

        game = self._game()
        released = []
        with (
            patch.object(self.runner, "_build_platform_action_command", return_value=["igor", "Run"]),
            patch.object(self.runner, "_run_igor_command", return_value=game) as launch,
            patch.object(self.runner, "_hold_lease_until_exit", side_effect=lambda p, lease: released.append(lease)),
        ):
            result = self.runner._run_project_classic_approach("Windows", background=True)
        self.assertTrue(result["ok"])
        log_file = launch.call_args.kwargs["output_file"]
        self.assertEqual(str(log_file), result["log_file"])
        self.assertEqual(self.runner._session_manager.get_current_session().log_file, str(log_file))
        # The lease stays held for the running game; a second launcher cannot take it.
        self.assertFalse(project_run_lock(self.project_root).try_acquire())
        released[0].release()

    def test_retry_reset_runs_under_the_machine_lock(self):
        events = []

        class _Lock:
            def __init__(self, operation, _root):
                self.operation = operation

            def __enter__(self):
                events.append(("lock", self.operation))

            def __exit__(self, *_exc):
                events.append(("unlock", self.operation))

        def attempt(*_args):
            self.runner.last_failure_retryable = len(events) == 0
            return False

        with (
            patch("gms_helpers.runner_support.execution.GameMakerMachineLock", _Lock),
            patch.object(self.runner, "_run_project_classic_approach", side_effect=attempt),
            patch.object(
                self.runner, "_reset_igor_transient_state", side_effect=lambda: events.append(("reset", None))
            ),
        ):
            self.runner.run_project_direct("Windows", output_location="project")
        self.assertEqual(events[:3], [("lock", "run-retry-reset"), ("reset", None), ("unlock", "run-retry-reset")])

    def test_igor_is_stopped_when_reading_its_output_fails(self):
        process = MagicMock()
        process.poll.return_value = None

        def lines():
            yield "ok\n"
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")

        process.stdout = lines()
        with self.assertRaises(UnicodeDecodeError):
            self.runner._stream_igor_output(process, "local run")
        process.terminate.assert_called_once()

    def test_igor_pipe_decodes_utf8_with_replacement(self):
        with patch("gms_helpers.runner_process.subprocess.Popen", return_value=SimpleNamespace(pid=1)) as popen:
            self.runner._run_igor_command(["/fake/Igor"])
        self.assertEqual(popen.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(popen.call_args.kwargs["errors"], "replace")
        # A foreground call stays in the caller's group so outer timeouts can stop it.
        self.assertNotIn("start_new_session", popen.call_args.kwargs)

    def test_background_igor_leads_its_own_process_group(self):
        log = self.project_root / "igor.log"
        with (
            patch("gms_helpers.runner_process.platform.system", return_value="Linux"),
            patch("gms_helpers.runner_process.subprocess.Popen", return_value=SimpleNamespace(pid=1)) as popen,
        ):
            self.runner._run_igor_command(["/fake/Igor"], output_file=log)
        # A later stop signals the run's group, so it must not be the launcher's.
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_licence_choice_across_accounts_is_the_newest_and_reported(self):
        base = self.project_root / "home" / ".config" / "GameMakerStudio2"
        older = base / "alice_1" / "licence.plist"
        newer = base / "bob_2" / "licence.plist"
        for path, mtime in ((older, 1_000_000), (newer, 2_000_000)):
            path.parent.mkdir(parents=True)
            path.write_text("licence")
            os.utime(path, (mtime, mtime))
        output = []
        with (
            patch("gms_helpers.runner_support.discovery.platform.system", return_value="Linux"),
            patch("gms_helpers.runner_support.discovery.Path.home", return_value=self.project_root / "home"),
            patch.dict(os.environ, {}, clear=True),
            patch("builtins.print", side_effect=lambda *a, **k: output.append(" ".join(map(str, a)))),
        ):
            self.assertEqual(self.runner.find_license_file(), newer)
        self.assertTrue(any("2 accounts" in line and str(newer) in line for line in output))


if __name__ == "__main__":
    unittest.main()
