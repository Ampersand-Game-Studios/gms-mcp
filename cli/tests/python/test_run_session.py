#!/usr/bin/env python3
"""
Tests for run_session.py - Persistent game session tracking.

Tests cover:
- RunSession dataclass serialization
- RunSessionManager session lifecycle (create, get, clear)
- Process status checking
- Cross-instance session persistence
"""

import json
import os
import select
import subprocess
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add source to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "src"))

from gms_helpers.run_session import (
    RunSession,
    RunSessionManager,
    get_session_manager,
)


class TestRunSession(unittest.TestCase):
    """Tests for the RunSession dataclass."""

    def test_run_session_creation(self):
        """Test creating a RunSession with required fields."""
        session = RunSession(
            run_id="test_run_123",
            pid=12345,
            exe_path="/path/to/game.exe",
            project_root="/path/to/project",
            started_at="2026-01-09T15:00:00",
        )

        self.assertEqual(session.run_id, "test_run_123")
        self.assertEqual(session.pid, 12345)
        self.assertEqual(session.exe_path, "/path/to/game.exe")
        self.assertEqual(session.project_root, "/path/to/project")
        self.assertEqual(session.started_at, "2026-01-09T15:00:00")

    def test_run_session_default_values(self):
        """Test RunSession has correct default values."""
        session = RunSession(
            run_id="test",
            pid=1,
            exe_path="/test",
            project_root="/test",
            started_at="2026-01-09T15:00:00",
        )

        self.assertEqual(session.platform_target, "Windows")
        self.assertEqual(session.runtime_type, "VM")
        self.assertIsNone(session.log_file)
        self.assertIsNone(session.bridge_port)
        self.assertIsNone(session.macos_igor_pid)
        self.assertIsNone(session.macos_igor_command)
        self.assertEqual(session.macos_runner_commands, {})
        self.assertEqual(session.macos_tail_commands, {})

    def test_run_session_custom_values(self):
        """Test RunSession with custom optional values."""
        session = RunSession(
            run_id="test",
            pid=1,
            exe_path="/test",
            project_root="/test",
            started_at="2026-01-09T15:00:00",
            platform_target="macOS",
            runtime_type="YYC",
            log_file="/path/to/log.txt",
            bridge_port=6502,
        )

        self.assertEqual(session.platform_target, "macOS")
        self.assertEqual(session.runtime_type, "YYC")
        self.assertEqual(session.log_file, "/path/to/log.txt")
        self.assertEqual(session.bridge_port, 6502)

    def test_run_session_to_dict(self):
        """Test serializing RunSession to dict."""
        session = RunSession(
            run_id="test_123",
            pid=99999,
            exe_path="/game.exe",
            project_root="/project",
            started_at="2026-01-09T15:00:00",
        )

        data = session.to_dict()

        self.assertIsInstance(data, dict)
        self.assertEqual(data["run_id"], "test_123")
        self.assertEqual(data["pid"], 99999)
        self.assertEqual(data["exe_path"], "/game.exe")
        self.assertEqual(data["project_root"], "/project")

    def test_run_session_from_dict(self):
        """Test deserializing RunSession from dict."""
        data = {
            "run_id": "from_dict_123",
            "pid": 54321,
            "exe_path": "/restored/game.exe",
            "project_root": "/restored/project",
            "started_at": "2026-01-09T16:00:00",
            "platform_target": "Windows",
            "runtime_type": "VM",
            "log_file": None,
            "bridge_port": None,
        }

        session = RunSession.from_dict(data)

        self.assertEqual(session.run_id, "from_dict_123")
        self.assertEqual(session.pid, 54321)
        self.assertEqual(session.exe_path, "/restored/game.exe")

    def test_run_session_from_dict_ignores_keys_from_other_versions(self):
        data = RunSession(
            run_id="newer", pid=1, exe_path="/g", project_root="/p", started_at="2026-01-01T00:00:00"
        ).to_dict()
        data["field_added_later"] = {"x": 1}
        self.assertEqual(RunSession.from_dict(data).run_id, "newer")

    def test_run_session_round_trip(self):
        """Test that to_dict -> from_dict preserves all data."""
        original = RunSession(
            run_id="round_trip_test",
            pid=11111,
            exe_path="/round/trip.exe",
            project_root="/round/trip",
            started_at="2026-01-09T17:00:00",
            platform_target="Linux",
            runtime_type="YYC",
            log_file="/logs/game.log",
            bridge_port=7777,
        )

        data = original.to_dict()
        restored = RunSession.from_dict(data)

        self.assertEqual(original.run_id, restored.run_id)
        self.assertEqual(original.pid, restored.pid)
        self.assertEqual(original.exe_path, restored.exe_path)
        self.assertEqual(original.project_root, restored.project_root)
        self.assertEqual(original.started_at, restored.started_at)
        self.assertEqual(original.platform_target, restored.platform_target)
        self.assertEqual(original.runtime_type, restored.runtime_type)
        self.assertEqual(original.log_file, restored.log_file)
        self.assertEqual(original.bridge_port, restored.bridge_port)


class TestRunSessionManager(unittest.TestCase):
    """Tests for RunSessionManager."""

    def setUp(self):
        """Create a temporary directory for test sessions."""
        self.temp_dir = tempfile.mkdtemp()
        self.manager = RunSessionManager(Path(self.temp_dir))

    def tearDown(self):
        """Clean up temporary directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_sessions_dir_created(self):
        """Test that sessions directory is created when needed."""
        sessions_dir = self.manager.sessions_dir
        self.assertFalse(sessions_dir.exists())

        self.manager._ensure_sessions_dir()

        self.assertTrue(sessions_dir.exists())

    def test_create_session(self):
        """Test creating a new session."""
        session = self.manager.create_session(
            pid=12345,
            exe_path="/test/game.exe",
            platform_target="Windows",
            runtime_type="VM",
        )

        self.assertIsInstance(session, RunSession)
        self.assertEqual(session.pid, 12345)
        self.assertEqual(session.exe_path, "/test/game.exe")
        self.assertTrue(session.run_id.startswith("run_"))

    def test_create_session_persists_to_disk(self):
        """Test that created session is written to disk."""
        session = self.manager.create_session(
            pid=99999,
            exe_path="/persisted/game.exe",
        )

        session_file = self.manager._current_session_path()
        self.assertTrue(session_file.exists())

        with open(session_file, "r") as f:
            data = json.load(f)

        self.assertEqual(data["pid"], 99999)
        self.assertEqual(data["exe_path"], "/persisted/game.exe")

    def test_get_current_session(self):
        """Test retrieving the current session."""
        # Create a session
        created = self.manager.create_session(
            pid=11111,
            exe_path="/get/test.exe",
        )

        # Retrieve it
        retrieved = self.manager.get_current_session()

        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved.pid, created.pid)
        self.assertEqual(retrieved.run_id, created.run_id)

    def test_get_current_session_none_when_empty(self):
        """Test get_current_session returns None when no session exists."""
        result = self.manager.get_current_session()
        self.assertIsNone(result)

    def test_get_current_session_handles_corrupted_file(self):
        """Test get_current_session handles corrupted JSON gracefully."""
        sessions_dir = self.manager.sessions_dir
        sessions_dir.mkdir(parents=True)

        # Write invalid JSON
        session_file = sessions_dir / "current.json"
        with open(session_file, "w") as f:
            f.write("{ invalid json }")

        result = self.manager.get_current_session()
        self.assertIsNone(result)

    def test_clear_session(self):
        """Test clearing the current session."""
        # Create a session
        session = self.manager.create_session(pid=22222, exe_path="/clear/test.exe")

        # Verify it exists
        self.assertIsNotNone(self.manager.get_current_session())

        # Clear it
        result = self.manager.clear_session(session.run_id)

        self.assertTrue(result)
        self.assertIsNone(self.manager.get_current_session())
        # A second (concurrent) stop clearing the same run is harmless.
        self.assertFalse(self.manager.clear_session(session.run_id))

    def test_clear_session_returns_false_when_empty(self):
        """Test clear_session returns False when no session exists."""
        result = self.manager.clear_session("run_missing")
        self.assertFalse(result)

    def test_clear_session_keeps_a_newer_run(self):
        old = self.manager.create_session(pid=22222, exe_path="/old.exe")
        new = self.manager.create_session(pid=33333, exe_path="/new.exe")
        self.assertFalse(self.manager.clear_session(old.run_id))
        self.assertEqual(self.manager.get_current_session().run_id, new.run_id)

    def test_generate_run_id_unique(self):
        """Test that generated run IDs are unique."""
        ids = set()
        for _ in range(100):
            run_id = self.manager._generate_run_id()
            self.assertNotIn(run_id, ids)
            ids.add(run_id)
            time.sleep(0.001)  # Small delay to ensure different timestamps

    def test_generate_run_id_format(self):
        """Test run ID format is run_<timestamp>."""
        run_id = self.manager._generate_run_id()
        self.assertTrue(run_id.startswith("run_"))
        # Should be run_ followed by timestamp in milliseconds
        timestamp_part = run_id[4:]
        self.assertTrue(timestamp_part.isdigit())


class TestRunSessionManagerProcessChecks(unittest.TestCase):
    """Tests for process checking functionality."""

    def setUp(self):
        """Create a temporary directory for test sessions."""
        self.temp_dir = tempfile.mkdtemp()
        self.manager = RunSessionManager(Path(self.temp_dir))

    def tearDown(self):
        """Clean up temporary directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_is_process_alive_current_process(self):
        """Test is_process_alive returns True for the current process."""
        current_pid = os.getpid()
        self.assertTrue(self.manager.is_process_alive(current_pid))

    def test_is_process_alive_nonexistent_process(self):
        """Test is_process_alive returns False for non-existent process."""
        # Use a very high PID that's unlikely to exist
        fake_pid = 999999999
        self.assertFalse(self.manager.is_process_alive(fake_pid))

    @patch("subprocess.run")
    def test_is_process_alive_timeout(self, mock_run):
        """Test is_process_alive handles timeout gracefully."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="tasklist", timeout=5)

        result = self.manager.is_process_alive(12345)
        self.assertFalse(result)

    def test_create_session_records_process_identity(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/identity/test.exe")
        self.assertTrue(session.process_started)
        self.assertTrue(session.process_exe)
        self.assertTrue(self.manager.owns_process(session))

    def test_recycled_pid_is_not_owned_or_signalled(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/identity/test.exe")
        session.process_started = "an earlier process"
        with (
            patch("gms_helpers.run_session.process_identity", return_value=("a later process", session.process_exe)),
            patch("gms_helpers.run_session.os.kill") as mock_kill,
            patch("gms_helpers.run_session.os.killpg", create=True) as mock_killpg,
            patch("gms_helpers.run_session.subprocess.run") as mock_taskkill,
        ):
            self.assertFalse(self.manager.owns_process(session))
            self.assertFalse(self.manager.kill_process(session, force=True))
        mock_kill.assert_not_called()
        mock_killpg.assert_not_called()
        mock_taskkill.assert_not_called()

    def test_stop_never_signals_a_reused_pid(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/identity/test.exe")
        data = session.to_dict()
        data["process_exe"] = "/some/other/program"
        (self.manager.sessions_dir / "current.json").write_text(json.dumps(data), encoding="utf-8")
        with patch.object(self.manager, "kill_process") as mock_kill:
            result = self.manager.stop_game()
        mock_kill.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertIsNone(self.manager.get_current_session())

    def test_session_without_recorded_identity_is_not_owned(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/identity/test.exe")
        session.process_started = None
        self.assertFalse(self.manager.owns_process(session))

    @patch("gms_helpers.run_session.os.kill")
    @patch("gms_helpers.run_session.os.killpg", create=True)
    @patch("gms_helpers.run_session.os.getpgrp", return_value=900, create=True)
    @patch("gms_helpers.run_session.os.getpgid", return_value=12345, create=True)
    @patch("gms_helpers.run_session.platform.system", return_value="Darwin")
    def test_kill_process_uses_process_group(self, mock_system, mock_getpgid, mock_getpgrp, mock_killpg, mock_kill):
        """A run that leads its own process group is stopped with its whole group."""
        session = RunSession(
            run_id="r", pid=12345, exe_path="/g", project_root="/p", started_at="", process_started="t", process_exe="e"
        )
        with patch.object(self.manager, "owns_process", return_value=True):
            self.manager.kill_process(session, force=True)
        expected_signal = getattr(signal, "SIGKILL", signal.SIGTERM)

        mock_getpgid.assert_called_once_with(12345)
        mock_getpgrp.assert_called_once_with()
        mock_killpg.assert_called_once_with(12345, expected_signal)
        mock_kill.assert_not_called()

    @patch("gms_helpers.run_session.os.kill")
    @patch("gms_helpers.run_session.os.killpg", create=True)
    @patch("gms_helpers.run_session.os.getpgrp", return_value=900, create=True)
    @patch("gms_helpers.run_session.os.getpgid", return_value=1000, create=True)
    @patch("gms_helpers.run_session.platform.system", return_value="Linux")
    def test_kill_process_never_signals_an_inherited_group(
        self, mock_system, mock_getpgid, mock_getpgrp, mock_killpg, mock_kill
    ):
        """A run in its launcher's group (another process leads it) is signalled alone."""
        session = RunSession(
            run_id="r", pid=12345, exe_path="/g", project_root="/p", started_at="", process_started="t", process_exe="e"
        )
        with (
            patch.object(self.manager, "owns_process", return_value=True),
            patch("gms_helpers.transactions._descendant_pids", return_value=set()),
        ):
            self.assertTrue(self.manager.kill_process(session))

        mock_killpg.assert_not_called()
        mock_kill.assert_called_once_with(12345, signal.SIGTERM)

    @patch("gms_helpers.run_session.os.kill")
    @patch("gms_helpers.run_session.os.killpg", create=True)
    @patch("gms_helpers.run_session.os.getpgrp", return_value=900, create=True)
    @patch("gms_helpers.run_session.os.getpgid", return_value=1000, create=True)
    @patch("gms_helpers.run_session.platform.system", return_value="Linux")
    def test_stopping_a_foreground_igor_also_stops_the_game_it_started(
        self, mock_system, mock_getpgid, mock_getpgrp, mock_killpg, mock_kill
    ):
        """Regression: signalling only Igor left its game running after the stop reported success."""
        session = RunSession(
            run_id="r", pid=12345, exe_path="/g", project_root="/p", started_at="", process_started="t", process_exe="e"
        )
        with (
            patch.object(self.manager, "owns_process", return_value=True),
            patch("gms_helpers.transactions._descendant_pids", return_value={12346, 12347}),
        ):
            self.assertTrue(self.manager.kill_process(session))

        mock_killpg.assert_not_called()
        signalled = [call.args for call in mock_kill.call_args_list]
        self.assertEqual(signalled[0], (12345, signal.SIGTERM))
        self.assertEqual(sorted(signalled[1:]), [(12346, signal.SIGTERM), (12347, signal.SIGTERM)])

    @unittest.skipIf(os.name == "nt", "process groups are POSIX")
    def test_stop_from_another_group_spares_the_launcher_and_its_other_children(self):
        """Regression: a stop from another process once killed the group the run inherited."""
        launcher = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys, time\n"
                # /bin/sleep, not Python: macOS framework Pythons re-exec themselves, which
                # changes the process name the session recorded and so its ownership.
                "sleeper = ['/bin/sleep', '60']\n"
                "bystander = subprocess.Popen(sleeper)\n"
                "run = subprocess.Popen(sleeper)\n"
                "print(bystander.pid, run.pid, flush=True)\n"
                "print('stopped', run.wait(), flush=True)\n"
                "time.sleep(60)\n",
            ],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        assert launcher.stdout is not None
        bystander_pid, run_pid = map(int, launcher.stdout.readline().split())

        def alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except OSError:
                return False
            return True

        try:
            session = self.manager.create_session(pid=run_pid, exe_path=sys.executable)
            self.assertTrue(self.manager.kill_process(session))
            # The launcher reaps the run and reports it; a launcher that was signalled too reports nothing.
            ready, _, _ = select.select([launcher.stdout], [], [], 10)
            self.assertTrue(ready, "the recorded run was not stopped")
            self.assertTrue(launcher.stdout.readline().startswith("stopped"), "the launcher was signalled")
            self.assertIsNone(launcher.poll(), "the launcher sharing the run's group was signalled")
            self.assertTrue(alive(bystander_pid), "an unrelated process in the run's group was signalled")
        finally:
            for pid in (bystander_pid, run_pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            launcher.kill()
            launcher.wait(timeout=10)

    def test_new_log_path_prunes_old_logs(self):
        paths = []
        for _ in range(4):
            path = self.manager.new_log_path(keep=2)
            path.write_text("log", encoding="utf-8")
            paths.append(path)
        remaining = sorted(self.manager.sessions_dir.glob("run_*.log"))
        self.assertEqual(remaining, paths[-2:])


class TestRunSessionManagerStatus(unittest.TestCase):
    """Tests for get_session_status and stop_game."""

    def setUp(self):
        """Create a temporary directory for test sessions."""
        self.temp_dir = tempfile.mkdtemp()
        self.manager = RunSessionManager(Path(self.temp_dir))

    def tearDown(self):
        """Clean up temporary directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_get_session_status_no_session(self):
        """Test status when no session exists."""
        status = self.manager.get_session_status()

        self.assertFalse(status["has_session"])
        self.assertFalse(status["running"])
        self.assertEqual(status["message"], "No game session found")

    def test_get_session_status_with_session(self):
        """Test status when session exists."""
        # Create a session with current process PID (so it shows as running)
        current_pid = os.getpid()
        self.manager.create_session(
            pid=current_pid,
            exe_path="/status/test.exe",
            platform_target="Windows",
            runtime_type="VM",
        )

        status = self.manager.get_session_status()

        self.assertTrue(status["has_session"])
        self.assertTrue(status["running"])
        self.assertEqual(status["pid"], current_pid)
        self.assertIn("run_", status["run_id"])

    def test_get_session_status_dead_process(self):
        """Test status when session exists but process is dead."""
        # Create a session with a fake PID
        self.manager.create_session(
            pid=999999999,  # Very unlikely to exist
            exe_path="/dead/test.exe",
        )

        status = self.manager.get_session_status()

        self.assertTrue(status["has_session"])
        self.assertFalse(status["running"])
        self.assertIn("not running", status["message"])

    def test_stop_game_no_session(self):
        """Test stop_game when no session exists."""
        result = self.manager.stop_game()

        # Nothing running is the state a stop asks for, so an agent's precautionary stop succeeds.
        self.assertTrue(result["ok"])
        self.assertFalse(result["stopped"])
        self.assertIn("nothing to stop", result["message"])

    def test_stop_game_already_stopped(self):
        """Test stop_game when process is already dead."""
        # Create a session with a fake PID
        self.manager.create_session(
            pid=999999999,  # Very unlikely to exist
            exe_path="/stopped/test.exe",
        )

        result = self.manager.stop_game()

        self.assertTrue(result["ok"])
        self.assertIn("already stopped", result["message"])

        # Session should be cleared
        self.assertIsNone(self.manager.get_current_session())


class TestStopRequests(unittest.TestCase):
    """A deliberate stop is recorded so the waiting run does not report it as a failure."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = RunSessionManager(Path(self.temp_dir))

    def tearDown(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_stop_is_recorded_before_the_game_is_signalled(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/stop/test.exe")
        marker = self.manager.sessions_dir / f"stop-{session.run_id}"
        seen = []

        def kill(_session, force=False):
            seen.append(marker.exists())
            return True

        with (
            patch.object(self.manager, "owns_process", side_effect=[True, False]),
            patch.object(self.manager, "kill_process", side_effect=kill),
            patch("gms_helpers.run_session.time.sleep"),
        ):
            result = self.manager.stop_game()

        self.assertTrue(result["ok"])
        self.assertEqual(seen, [True])
        self.assertTrue(self.manager.consume_stop_request(session.run_id))
        self.assertFalse(self.manager.consume_stop_request(session.run_id))

    def test_failed_stop_leaves_no_record(self):
        session = self.manager.create_session(pid=os.getpid(), exe_path="/stop/test.exe")
        with (
            patch.object(self.manager, "owns_process", return_value=True),
            patch.object(self.manager, "kill_process", return_value=False),
            patch("gms_helpers.run_session.time.sleep"),
        ):
            result = self.manager.stop_game()

        self.assertFalse(result["ok"])
        self.assertFalse(self.manager.consume_stop_request(session.run_id))

    def test_new_session_prunes_old_stop_records(self):
        self.manager._ensure_sessions_dir()
        old = self.manager.sessions_dir / "stop-old-run"
        recent = self.manager.sessions_dir / "stop-recent-run"
        old.touch()
        recent.touch()
        an_hour_and_more_ago = time.time() - 3700
        os.utime(old, (an_hour_and_more_ago, an_hour_and_more_ago))

        self.manager.create_session(pid=os.getpid(), exe_path="/stop/test.exe")

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())


class TestGetSessionManager(unittest.TestCase):
    """Tests for the get_session_manager convenience function."""

    def test_get_session_manager_default(self):
        """Test get_session_manager with default path."""
        manager = get_session_manager()
        self.assertIsInstance(manager, RunSessionManager)

    def test_get_session_manager_custom_path(self):
        """Test get_session_manager with custom path."""
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = get_session_manager(temp_dir)
            self.assertIsInstance(manager, RunSessionManager)
            self.assertEqual(manager.project_root, Path(temp_dir).resolve())


class TestSessionPersistenceAcrossInstances(unittest.TestCase):
    """Test that sessions persist across manager instances."""

    def setUp(self):
        """Create a temporary directory for test sessions."""
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        """Clean up temporary directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_session_survives_new_instance(self):
        """Test that a session created by one instance can be read by another."""
        # Create session with first instance
        manager1 = RunSessionManager(Path(self.temp_dir))
        session = manager1.create_session(
            pid=12345,
            exe_path="/persist/test.exe",
        )
        original_run_id = session.run_id

        # Delete the first manager
        del manager1

        # Create new instance
        manager2 = RunSessionManager(Path(self.temp_dir))

        # Should be able to read the session
        retrieved = manager2.get_current_session()

        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved.run_id, original_run_id)
        self.assertEqual(retrieved.pid, 12345)

    def test_status_works_across_instances(self):
        """Test get_session_status works with session from different instance."""
        # Create session with first instance
        manager1 = RunSessionManager(Path(self.temp_dir))
        manager1.create_session(
            pid=os.getpid(),  # Use current PID so it shows as running
            exe_path="/cross/instance.exe",
        )
        del manager1

        # Check status with new instance
        manager2 = RunSessionManager(Path(self.temp_dir))
        status = manager2.get_session_status()

        self.assertTrue(status["has_session"])
        self.assertTrue(status["running"])


class TestEdgeCases(unittest.TestCase):
    """Test edge cases and error handling."""

    def setUp(self):
        """Create a temporary directory for test sessions."""
        self.temp_dir = tempfile.mkdtemp()
        self.manager = RunSessionManager(Path(self.temp_dir))

    def tearDown(self):
        """Clean up temporary directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_create_session_with_optional_fields(self):
        """Test creating session with all optional fields."""
        session = self.manager.create_session(
            pid=55555,
            exe_path="/optional/test.exe",
            platform_target="macOS",
            runtime_type="YYC",
            log_file="/logs/game.log",
            bridge_port=6502,
        )

        self.assertEqual(session.platform_target, "macOS")
        self.assertEqual(session.runtime_type, "YYC")
        self.assertEqual(session.log_file, "/logs/game.log")
        self.assertEqual(session.bridge_port, 6502)

    def test_session_with_special_characters_in_path(self):
        """Test session handles paths with special characters."""
        session = self.manager.create_session(
            pid=66666,
            exe_path="/path with spaces/game (1).exe",
        )

        # Retrieve and verify
        retrieved = self.manager.get_current_session()
        self.assertEqual(retrieved.exe_path, "/path with spaces/game (1).exe")

    def test_multiple_create_overwrites(self):
        """Test that creating a new session overwrites the old one."""
        session1 = self.manager.create_session(pid=11111, exe_path="/first.exe")
        session2 = self.manager.create_session(pid=22222, exe_path="/second.exe")

        # Only the second session should exist
        current = self.manager.get_current_session()
        self.assertEqual(current.pid, 22222)
        self.assertNotEqual(current.run_id, session1.run_id)


if __name__ == "__main__":
    unittest.main()
