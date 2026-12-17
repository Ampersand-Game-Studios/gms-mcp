#!/usr/bin/env python3
"""Test suite for agent setup functionality."""

import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"


class TestAgentSetupFullCoverage(unittest.TestCase):
    """Additional tests to exercise agent_setup.py error paths."""

    agent_setup_script = SRC_ROOT / "gms_helpers" / "agent_setup.py"

    def test_setup_powershell_function_missing_script(self):
        """Test setup_powershell_function when gms.py doesn't exist."""
        from gms_helpers.agent_setup import setup_powershell_function

        with patch("gms_helpers.agent_setup.__file__", "/fake/path/agent_setup.py"):
            with patch("pathlib.Path.exists", return_value=False):
                result = setup_powershell_function()
                self.assertFalse(result)

    def test_setup_bash_alias_missing_script(self):
        """Test setup_bash_alias when gms.py doesn't exist."""
        from gms_helpers.agent_setup import setup_bash_alias

        with patch("gms_helpers.agent_setup.__file__", "/fake/path/agent_setup.py"):
            with patch("pathlib.Path.exists", return_value=False):
                result = setup_bash_alias()
                self.assertFalse(result)

    def test_setup_bash_alias_never_executes_shell(self):
        """Alias setup prints safely quoted instructions without executing a shell."""
        from gms_helpers.agent_setup import setup_bash_alias

        with patch("gms_helpers.agent_setup.__file__", str(self.agent_setup_script)):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("os.system", side_effect=AssertionError("Shell execution")) as shell:
                    result = setup_bash_alias()
                    self.assertTrue(result)
                    shell.assert_not_called()

    def test_test_gms_command_timeout(self):
        """Test test_gms_command when subprocess times out."""
        from gms_helpers.agent_setup import test_gms_command

        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gms", 5)):
            result = test_gms_command()
            self.assertFalse(result)

    def test_test_gms_command_subprocess_error(self):
        """Test test_gms_command when subprocess raises SubprocessError."""
        from gms_helpers.agent_setup import test_gms_command

        with patch("subprocess.run", side_effect=subprocess.SubprocessError("Test error")):
            result = test_gms_command()
            self.assertFalse(result)

    def test_slow_gms_is_not_treated_as_missing(self):
        from gms_helpers import agent_setup

        with (
            patch.object(agent_setup, "_find_gms_on_path", return_value="/usr/local/bin/gms"),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gms", 5)) as run,
        ):
            self.assertEqual(agent_setup.probe_gms_command(), "unresponsive")
            agent_setup.auto_setup()
        # Only the two probes ran; the installer was never launched over the existing gms.
        self.assertTrue(all("gms_helpers.install" not in call.args[0] for call in run.call_args_list))

    def test_gms_lookup_uses_bare_name_so_pathext_applies(self):
        from gms_helpers import agent_setup

        with patch("gms_helpers.agent_setup.shutil.which", return_value=None) as which:
            agent_setup._find_gms_on_path()
        if which.called:
            self.assertEqual(which.call_args.args[0], "gms")

    def test_setup_powershell_direct_execution_exception(self):
        """Test setup_powershell_function when direct execution test raises exception."""
        from gms_helpers.agent_setup import setup_powershell_function

        with patch("gms_helpers.agent_setup.__file__", str(self.agent_setup_script)):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("subprocess.run", side_effect=Exception("Test execution error")):
                    result = setup_powershell_function()
                    self.assertFalse(result)

    def test_preferred_python_command_returns_string(self):
        """Preferred python command helper should always return a non-empty string."""
        from gms_helpers.agent_setup import _preferred_python_command

        cmd = _preferred_python_command()
        self.assertTrue(isinstance(cmd, str))
        self.assertTrue(len(cmd) > 0)

    def test_main_reports_alias_only_setup_as_not_installed(self):
        """content CLI-15 / code SETUU-04: an alias to run is not a finished setup."""
        from gms_helpers import agent_setup

        with (
            patch.object(agent_setup, "probe_gms_command", return_value="missing"),
            patch.object(agent_setup, "test_gms_command", return_value=False),
            patch.object(agent_setup, "detect_shell", return_value="bash"),
            patch("subprocess.run"),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            self.assertFalse(agent_setup.main())
        text = out.getvalue()
        self.assertIn("alias gms=", text)
        self.assertNotIn("Setup complete", text)
        self.assertIn("[WARN] gms is not installed. Run the alias above, then check it with: gms --version", text)

    def test_main_reports_failure_when_no_snippet_could_be_printed(self):
        from gms_helpers import agent_setup

        with (
            patch.object(agent_setup, "probe_gms_command", return_value="missing"),
            patch.object(agent_setup, "test_gms_command", return_value=False),
            patch.object(agent_setup, "detect_shell", return_value="bash"),
            patch.object(agent_setup, "setup_bash_alias", return_value=False),
            patch("subprocess.run"),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            self.assertFalse(agent_setup.main())
        self.assertIn("[ERROR] Setup failed", out.getvalue())

    def test_main_execution_success(self):
        """Test main execution path with a mocked successful setup."""
        test_script = f"""
import sys
sys.path.insert(0, {str(SRC_ROOT)!r})
from gms_helpers.agent_setup import main
import unittest.mock as mock

with mock.patch("gms_helpers.agent_setup.test_gms_command", return_value=True):
    success = main()
    if success:
        print("SUCCESS")
"""
        result = subprocess.run(
            [sys.executable, "-c", test_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(SRC_ROOT)},
        )

        if "Setup complete" not in result.stdout:
            print(f"DEBUG: Return code: {result.returncode}")
            print(f"DEBUG: Stdout: '{result.stdout}'")
            print(f"DEBUG: Stderr: '{result.stderr}'")
        self.assertIn("Setup complete", result.stdout)


if __name__ == "__main__":
    unittest.main()
