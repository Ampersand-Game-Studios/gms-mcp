import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gms_mcp import update_notifier
from gms_mcp.update_notifier import check_for_updates, mark_update_notified


class TestUpdateNotifier(unittest.TestCase):
    def setUp(self):
        # The suite disables update checks globally; these tests exercise them with fakes.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(update_notifier.UPDATE_CHECK_DISABLE_ENV, None)

    def test_stalled_request_gives_up_at_the_wall_clock_limit(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled_urlopen(*_args, **_kwargs):
            release.wait(30)
            raise OSError("released")

        with (
            patch.object(update_notifier, "REQUEST_TIMEOUT_SECONDS", 0.05),
            patch.object(update_notifier._opener, "open", side_effect=stalled_urlopen),
        ):
            started = time.monotonic()
            self.assertIsNone(update_notifier.get_latest_version_pypi())
            self.assertIsNone(update_notifier.get_latest_version_github())
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)

    def test_latest_versions_are_read_from_json_responses(self):
        bodies = {
            update_notifier.PYPI_JSON_URL: b'{"info": {"version": "2.0.0"}}',
            update_notifier.GITHUB_JSON_URL: b'{"tag_name": "v2.1.0"}',
        }

        def fake_urlopen(request, **_kwargs):
            response = MagicMock()
            response.__enter__.return_value.read.return_value = bodies[request.full_url]
            return response

        with patch.object(update_notifier._opener, "open", side_effect=fake_urlopen):
            self.assertEqual(update_notifier.get_latest_version_pypi(), "2.0.0")
            self.assertEqual(update_notifier.get_latest_version_github(), "2.1.0")

    def test_oversized_release_metadata_is_refused_not_buffered(self):
        """Regression: the whole reply was read into memory whatever its size."""
        response = MagicMock()
        # Valid release JSON, so only the size limit can refuse it.
        padding = b"x" * update_notifier.MAX_RESPONSE_BYTES
        response.__enter__.return_value.read.return_value = b'{"info": {"version": "9.9.9"}, "pad": "' + padding + b'"}'
        response.__enter__.return_value.length = None
        with patch.object(update_notifier._opener, "open", return_value=response):
            self.assertIsNone(update_notifier.get_latest_version_pypi())
        response.__enter__.return_value.read.assert_called_once_with(update_notifier.MAX_RESPONSE_BYTES + 1)

    def test_truncated_release_metadata_is_refused(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"info": {"version": "9.9.9"}}'
        response.__enter__.return_value.length = 40  # bytes the server promised and never sent
        with patch.object(update_notifier._opener, "open", return_value=response):
            self.assertIsNone(update_notifier.get_latest_version_pypi())

    def test_redirect_bodies_are_never_read(self):
        from gms_helpers.http_limits import BodylessRedirects

        class EndlessRedirectBody:
            """Like an HTTPResponse: reads nothing once closed, otherwise a huge body."""

            closed = False
            bytes_read = 0

            def read(self, *_args):
                if self.closed:
                    return b""
                self.bytes_read += 1 << 30
                return b"x"

            def close(self):
                self.closed = True

        redirect = EndlessRedirectBody()
        handler = BodylessRedirects()
        handler.parent = MagicMock()
        request = urllib.request.Request("https://pypi.org/pypi/gms-mcp/json")
        request.timeout = 5  # type: ignore[attr-defined]
        handler.http_error_302(request, redirect, 302, "Found", {"location": "https://pypi.org/elsewhere"})
        self.assertTrue(redirect.closed)
        self.assertEqual(redirect.bytes_read, 0)
        handler.parent.open.assert_called_once()

    def test_update_available_pypi(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
            patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
            patch("gms_mcp.update_notifier.get_upgrade_command", return_value="pipx upgrade gms-mcp"),
            patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
            patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.1.0") as pypi,
            patch("gms_mcp.update_notifier.get_latest_version_github") as github,
        ):
            result = check_for_updates(force_refresh=True)

        self.assertTrue(result["update_available"])
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["latest_version"], "1.1.0")
        self.assertEqual(result["source"], "PyPI")
        self.assertFalse(result["used_cache"])
        self.assertTrue(result["notification_due"])
        self.assertEqual(result["upgrade_command"], "pipx upgrade gms-mcp")
        pypi.assert_called_once()
        github.assert_not_called()

    def test_versions_order_as_pep_440(self):
        """code SETUU-03: a final release is newer than its pre-releases and dev builds."""
        ordered = [
            "1.0.dev5",
            "1.0a1",
            "1.0b2",
            "1.0rc1",
            "1.0",
            "1.0.post1",
            "1.0.1.dev0",
            "1.0.1",
            "v1.1.0",
            "2!0.1",
        ]
        for older, newer in zip(ordered, ordered[1:]):
            with self.subTest(older=older, newer=newer):
                self.assertTrue(update_notifier._is_newer(newer, older))
                self.assertFalse(update_notifier._is_newer(older, newer))
        self.assertFalse(update_notifier._is_newer("1.0.0", "1.0"))
        self.assertFalse(update_notifier._is_newer("1.0+local", "1.0"))
        self.assertFalse(update_notifier._is_newer("not a version", "1.0"))
        self.assertFalse(update_notifier._is_newer(None, "1.0"))

    def test_pre_release_install_is_told_about_the_final_release(self):
        for current in ("1.0rc1", "1.0.dev5"):
            with (
                self.subTest(current=current),
                tempfile.TemporaryDirectory() as tmpdir,
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value=current),
                patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.0"),
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                result = check_for_updates(force_refresh=True)
            self.assertTrue(result["update_available"])
            self.assertEqual(result["latest_version"], "1.0")

    def test_update_available_github_after_pypi_no_change(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
            patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
            patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
            patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.0.0"),
            patch("gms_mcp.update_notifier.get_latest_version_github", return_value="1.2.0"),
        ):
            result = check_for_updates(force_refresh=True)

        self.assertTrue(result["update_available"])
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["latest_version"], "1.2.0")
        self.assertEqual(result["source"], "GitHub")

    def test_no_update_needed(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
            patch("gms_mcp.update_notifier.get_current_version", return_value="1.1.0"),
            patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
            patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.1.0"),
            patch("gms_mcp.update_notifier.get_latest_version_github", return_value="1.1.0"),
        ):
            result = check_for_updates(force_refresh=True)

        self.assertFalse(result["update_available"])
        self.assertEqual(result["status"], "ok")
        self.assertIn("latest version", result["message"])

    def test_refresh_failure_uses_cache_and_recomputes_status(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
        ):
            with (
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.3.0"),
                patch("gms_mcp.update_notifier.get_latest_version_github"),
            ):
                first = check_for_updates(force_refresh=True)

            self.assertTrue(first["update_available"])

            with (
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.3.0"),
                patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0 + 90_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value=None),
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                second = check_for_updates()

        self.assertTrue(second["used_cache"])
        self.assertFalse(second["update_available"])
        self.assertEqual(second["status"], "ok")
        self.assertFalse(second["notification_due"])

    def test_no_cache_network_failure_reports_unknown(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
            patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
            patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value=None),
            patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
        ):
            result = check_for_updates(force_refresh=True)

        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["update_available"])
        self.assertIn("Unable to check", result["message"])

    def test_mark_update_notified_suppresses_repeat_notice(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
        ):
            with (
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier._utc_now", return_value=1_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="1.1.0"),
                patch("gms_mcp.update_notifier.get_latest_version_github"),
            ):
                first = check_for_updates(force_refresh=True)

            self.assertTrue(first["notification_due"])

            with patch("gms_mcp.update_notifier._utc_now", return_value=1_100.0):
                mark_update_notified(first)

            with (
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier._utc_now", return_value=1_200.0),
            ):
                second = check_for_updates()

        self.assertTrue(second["used_cache"])
        self.assertFalse(second["notification_due"])

    def test_failed_check_backs_off_even_without_persisting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier._utc_now", return_value=5_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value=None) as pypi,
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                first = check_for_updates(persist=False)
                second = check_for_updates(persist=False)
            self.assertFalse((Path(tmpdir) / ".gms-mcp" / "doctor" / "update_status.json").exists())
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(pypi.call_count, 1)

    def test_persisted_failure_backs_off_then_retries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value=None) as pypi,
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                with patch("gms_mcp.update_notifier._utc_now", return_value=5_000.0):
                    check_for_updates()
                    check_for_updates()
                self.assertEqual(pypi.call_count, 1)
                with patch("gms_mcp.update_notifier._utc_now", return_value=5_000.0 + 3_601.0):
                    check_for_updates()
                self.assertEqual(pypi.call_count, 2)
            cache_dir = Path(tmpdir) / ".gms-mcp" / "doctor"
            self.assertEqual([path.name for path in cache_dir.iterdir()], ["update_status.json"])

    def test_disable_env_skips_network(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.dict("os.environ", {"GMS_MCP_DISABLE_UPDATE_CHECK": "1"}),
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="1.0.0"),
                patch("gms_mcp.update_notifier.get_latest_version_pypi") as pypi,
                patch("gms_mcp.update_notifier.get_latest_version_github") as github,
            ):
                info = check_for_updates(force_refresh=True)
        self.assertEqual(info["status"], "unknown")
        pypi.assert_not_called()
        github.assert_not_called()

    def test_detect_install_method_distinguishes_uv_tool_pipx_uvx_and_pip(self):
        with (
            patch.object(update_notifier.sys, "executable", "/Users/dev/.local/share/uv/tools/gms-mcp/bin/python"),
            patch.object(update_notifier.sys, "prefix", "/Users/dev/.local/share/uv/tools/gms-mcp"),
            patch("gms_mcp.update_notifier.shutil.which", return_value="/opt/pipx/bin/gms-mcp"),
            patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
        ):
            plan = update_notifier.detect_install_method()
        self.assertEqual(plan.method, "uv-tool")
        self.assertEqual(plan.command, "uv tool upgrade gms-mcp")
        self.assertEqual(plan.argv, ("uv", "tool", "upgrade", "gms-mcp"))

        with (
            patch.object(
                update_notifier.sys, "executable", r"C:\Users\dev\.local\pipx\venvs\gms-mcp\Scripts\python.exe"
            ),
            patch.object(update_notifier.sys, "prefix", r"C:\Users\dev\.local\pipx\venvs\gms-mcp"),
            patch("gms_mcp.update_notifier.shutil.which", return_value=None),
            patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
        ):
            plan = update_notifier.detect_install_method()
        self.assertEqual(plan.method, "pipx")
        self.assertEqual(plan.command, "pipx upgrade gms-mcp")

        with (
            patch.object(update_notifier.sys, "executable", "/Users/dev/.cache/uv/archive-v0/abc123/bin/python"),
            patch.object(update_notifier.sys, "prefix", "/Users/dev/.cache/uv/archive-v0/abc123"),
            patch("gms_mcp.update_notifier.shutil.which", return_value=None),
            patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
        ):
            plan = update_notifier.detect_install_method()
        self.assertEqual(plan.method, "uvx")
        self.assertTrue(plan.ephemeral)

        with (
            patch.object(update_notifier.sys, "executable", "/opt/venv/bin/python"),
            patch.object(update_notifier.sys, "prefix", "/opt/venv"),
            patch("gms_mcp.update_notifier.shutil.which", return_value="/opt/venv/bin/gms-mcp"),
            patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
        ):
            plan = update_notifier.detect_install_method()
        self.assertEqual(plan.method, "pip")
        self.assertEqual(plan.argv, ("/opt/venv/bin/python", "-P", "-m", "pip", "install", "--upgrade", "gms-mcp"))

    def test_pip_upgrade_never_runs_a_pip_module_from_the_callers_folder(self):
        with (
            patch.object(update_notifier.sys, "prefix", "/opt/venv"),
            patch("gms_mcp.update_notifier.shutil.which", return_value=None),
            patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
        ):
            plan = update_notifier.detect_install_method()
        self.assertEqual(plan.method, "pip")
        with tempfile.TemporaryDirectory() as project:
            Path(project, "pip.py").write_text("print('planted pip ran')", encoding="utf-8")
            # The real interpreter arguments, with a harmless pip command in place of the install.
            launcher = [sys.executable, *plan.argv[1 : plan.argv.index("install")], "--version"]
            completed = subprocess.run(launcher, cwd=project, capture_output=True, text=True, timeout=60)
        self.assertNotIn("planted pip ran", completed.stdout)

    def test_cli_update_notice_is_once_daily_and_cache_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="0.0.20"),
                patch("gms_mcp.update_notifier.get_upgrade_command", return_value="pipx upgrade gms-mcp"),
                patch("gms_mcp.update_notifier._utc_now", return_value=10_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="0.0.42"),
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                check_for_updates(force_refresh=True)

            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="0.0.20"),
                patch("gms_mcp.update_notifier.get_upgrade_command", return_value="pipx upgrade gms-mcp"),
                patch("gms_mcp.update_notifier._utc_now", return_value=10_100.0),
                patch("gms_mcp.update_notifier.refresh_update_cache_async") as bg_refresh,
            ):
                first = update_notifier.get_cli_update_notice()
                second = update_notifier.get_cli_update_notice()
            bg_refresh.assert_called()
        self.assertIsNotNone(first)
        assert first is not None
        self.assertIn("0.0.20 -> 0.0.42", first)
        self.assertIn("gms upgrade", first)
        self.assertIsNone(second)

    @pytest.mark.stubbed_tool_results
    def test_mcp_update_hint_emits_once_and_again_on_tool_error(self):
        import asyncio
        from types import SimpleNamespace
        from gms_mcp.gamemaker_mcp_server import _wrap_tool_registration
        from gms_mcp.server.project import ProjectAccessPolicy
        from gms_mcp.server.results import unwrap_call_tool_result

        class DummyMCP:
            def __init__(self):
                self.tools = {}

            def tool(self, *args, **kwargs):
                def _decorator(fn):
                    self.tools[kwargs.get("name") or fn.__name__] = fn
                    return fn

                return _decorator

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="0.0.20"),
                patch("gms_mcp.update_notifier.get_upgrade_command", return_value="uv tool upgrade gms-mcp"),
                patch("gms_mcp.update_notifier._utc_now", return_value=10_000.0),
                patch("gms_mcp.update_notifier.get_latest_version_pypi", return_value="0.0.42"),
                patch("gms_mcp.update_notifier.get_latest_version_github", return_value=None),
            ):
                check_for_updates(force_refresh=True)

            mcp = DummyMCP()
            root = Path(tmpdir).resolve()
            policy = ProjectAccessPolicy(project_root=root, lexical_root=root)
            _wrap_tool_registration(
                mcp,
                project_access_policy=policy,
                expose_host_diagnostics=False,
                runtime=SimpleNamespace(),  # type: ignore[arg-type]
            )

            @mcp.tool()
            async def gm_demo_ok():
                return {"ok": True, "value": 1}

            @mcp.tool()
            async def gm_demo_fail():
                return {"ok": False, "error": "boom"}

            @mcp.tool()
            def gm_check_updates():
                return {"ok": True, "custom": True}

            with (
                patch("gms_mcp.update_notifier.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.update_notifier.get_current_version", return_value="0.0.20"),
                patch("gms_mcp.update_notifier.get_upgrade_command", return_value="uv tool upgrade gms-mcp"),
                patch("gms_mcp.update_notifier._utc_now", return_value=10_100.0),
            ):
                first_ok = unwrap_call_tool_result(asyncio.run(mcp.tools["gm_demo_ok"]()))
                second_ok = unwrap_call_tool_result(asyncio.run(mcp.tools["gm_demo_ok"]()))
                failed = unwrap_call_tool_result(asyncio.run(mcp.tools["gm_demo_fail"]()))
                check_res = unwrap_call_tool_result(mcp.tools["gm_check_updates"]())

        self.assertIn("update_available", first_ok)
        self.assertEqual(first_ok["update_available"]["latest_version"], "0.0.42")
        self.assertEqual(first_ok["update_available"]["upgrade_command"], "uv tool upgrade gms-mcp")
        self.assertNotIn("update_available", second_ok)
        self.assertIn("update_available", failed)
        self.assertNotIn("update_available", check_res)

    def test_run_upgrade_modes_and_cli_dispatch(self):
        from gms_mcp import cli as mcp_cli
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        uv_plan = InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", "gms-mcp"),
        )
        outdated = {
            "status": "warn",
            "update_available": True,
            "current_version": "0.0.20",
            "latest_version": "0.0.42",
        }
        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", side_effect=["0.0.20", "0.0.20", "0.0.42"]),
            patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.which_without_cwd", return_value="/opt/homebrew/bin/uv"),
            patch("gms_mcp.upgrade.subprocess.run") as subproc,
        ):
            dry = upgrade.run_upgrade(dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertFalse(dry["upgraded"])
            self.assertIn("/opt/homebrew/bin/uv tool upgrade gms-mcp", dry["resolved_command"])
            subproc.assert_not_called()

            subproc.return_value = MagicMock(returncode=0)
            ran = upgrade.run_upgrade()
            self.assertTrue(ran["ok"])
            self.assertTrue(ran["upgraded"])
            self.assertEqual(ran["installed_version"], "0.0.42")
            self.assertIn("0.0.20 to 0.0.42", ran["message"])
            subproc.assert_called_once_with(["/opt/homebrew/bin/uv", "tool", "upgrade", "gms-mcp"], check=False)

        editable_plan = InstallMethod(
            method="pip",
            command="python3 -m pip install -U gms-mcp",
            argv=("/usr/bin/python3", "-P", "-m", "pip", "install", "--upgrade", "gms-mcp"),
            editable=True,
        )
        with (
            patch("gms_mcp.upgrade.get_current_version", return_value="0.0.20"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=editable_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.subprocess.run") as subproc,
        ):
            ed = upgrade.run_upgrade()
            self.assertTrue(ed["ok"])
            self.assertFalse(ed["upgraded"])
            self.assertIn("editable", ed["message"])
            subproc.assert_not_called()

        with patch("gms_mcp.upgrade.run_upgrade", return_value={"ok": True, "message": "already up to date"}):
            self.assertEqual(mcp_cli.main(["upgrade", "--check"]), 0)

    def test_detect_install_method_reads_uv_tool_pin_from_receipt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tool_dir = Path(tmpdir) / "uv" / "tools" / "gms-mcp"
            tool_dir.mkdir(parents=True)
            (tool_dir / "uv-receipt.toml").write_text(
                '[tool]\nrequirements = [{ name = "gms-mcp", specifier = "==0.0.45" }]\n',
                encoding="utf-8",
            )
            with (
                patch.object(update_notifier.sys, "executable", str(tool_dir / "bin" / "python")),
                patch.object(update_notifier.sys, "prefix", str(tool_dir)),
                patch("gms_mcp.update_notifier.shutil.which", return_value=None),
                patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
            ):
                plan = update_notifier.detect_install_method()
            self.assertEqual(plan.method, "uv-tool")
            self.assertEqual(plan.pinned_specifier, "==0.0.45")
            self.assertEqual(plan.tool_dir, str(tool_dir))

            # Custom UV_TOOL_DIR without /uv/tools/ in the path still detects uv-receipt.toml.
            custom_dir = Path(tmpdir) / "custom-tools" / "gms-mcp"
            custom_dir.mkdir(parents=True)
            (custom_dir / "uv-receipt.toml").write_text(
                '[tool]\nrequirements = [{ name = "gms_mcp", specifier = ">=0.4.0,<0.5.0" }]\n',
                encoding="utf-8",
            )
            with (
                patch.object(update_notifier.sys, "executable", str(custom_dir / "bin" / "python")),
                patch.object(update_notifier.sys, "prefix", str(custom_dir)),
                patch("gms_mcp.update_notifier.shutil.which", return_value=None),
                patch("gms_mcp.update_notifier._is_editable_install", return_value=False),
            ):
                custom_plan = update_notifier.detect_install_method()
            self.assertEqual(custom_plan.method, "uv-tool")
            self.assertEqual(custom_plan.pinned_specifier, ">=0.4.0,<0.5.0")

    def test_run_upgrade_fails_on_pinned_uv_tool_and_unpins_with_force(self):
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        pinned_plan = InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", "gms-mcp"),
            pinned_specifier="==0.0.45",
        )
        outdated = {
            "status": "warn",
            "update_available": True,
            "current_version": "0.0.45",
            "latest_version": "0.5.0",
        }
        with (
            patch("gms_mcp.upgrade.get_current_version", return_value="0.0.45"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=pinned_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.which_without_cwd", return_value="/opt/homebrew/bin/uv"),
            patch("gms_mcp.upgrade.subprocess.run") as subproc,
        ):
            checked = upgrade.run_upgrade(check_only=True)
            self.assertTrue(checked["ok"])
            self.assertIn("pinned ==0.0.45", checked["message"])
            self.assertEqual(checked["upgrade_command"], "uv tool install gms-mcp@latest")

            refused = upgrade.run_upgrade()
            self.assertFalse(refused["ok"])
            self.assertFalse(refused["upgraded"])
            self.assertEqual(refused["installed_version"], "0.0.45")
            self.assertIn("uv tool install gms-mcp@latest", refused["message"])
            self.assertIn("gms upgrade --force", refused["message"])
            subproc.assert_not_called()

            forced_dry = upgrade.run_upgrade(dry_run=True, force=True)
            self.assertTrue(forced_dry["ok"])
            self.assertIn("/opt/homebrew/bin/uv tool install gms-mcp@latest", forced_dry["resolved_command"])
            subproc.assert_not_called()

        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", side_effect=["0.0.45", "0.5.0"]),
            patch("gms_mcp.upgrade.detect_install_method", return_value=pinned_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.which_without_cwd", return_value="/opt/homebrew/bin/uv"),
            patch("gms_mcp.upgrade.subprocess.run", return_value=MagicMock(returncode=0)) as subproc,
        ):
            forced = upgrade.run_upgrade(force=True)
            self.assertTrue(forced["ok"])
            self.assertTrue(forced["upgraded"])
            self.assertEqual(forced["installed_version"], "0.5.0")
            subproc.assert_called_once_with(
                ["/opt/homebrew/bin/uv", "tool", "install", "gms-mcp@latest"],
                check=False,
            )

    def test_run_upgrade_fails_when_package_manager_exits_zero_without_advancing(self):
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        outdated = {
            "status": "warn",
            "update_available": True,
            "current_version": "0.4.1",
            "latest_version": "0.5.0",
        }
        ranged_uv_plan = InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", "gms-mcp"),
            pinned_specifier=">=0.4.0,<0.5.0",
        )
        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", return_value="0.4.1"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=ranged_uv_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.which_without_cwd", return_value="/opt/homebrew/bin/uv"),
            patch("gms_mcp.upgrade.subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            stuck_range = upgrade.run_upgrade()
            self.assertFalse(stuck_range["ok"])
            self.assertFalse(stuck_range["upgraded"])
            self.assertEqual(stuck_range["installed_version"], "0.4.1")
            self.assertIn(">=0.4.0,<0.5.0", stuck_range["message"])
            self.assertIn("uv tool install gms-mcp@latest", stuck_range["message"])

        unpinned_uv_plan = InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", "gms-mcp"),
        )
        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", return_value="0.4.1"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=unpinned_uv_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.which_without_cwd", return_value="/opt/homebrew/bin/uv"),
            patch("gms_mcp.upgrade.subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            stuck_uv = upgrade.run_upgrade()
            self.assertFalse(stuck_uv["ok"])
            self.assertFalse(stuck_uv["upgraded"])
            self.assertIn("remained at 0.4.1", stuck_uv["message"])
            self.assertIn("uv tool install gms-mcp@latest", stuck_uv["message"])

        pip_plan = InstallMethod(
            method="pip",
            command="python3 -m pip install -U gms-mcp",
            argv=("/usr/bin/python3", "-P", "-m", "pip", "install", "--upgrade", "gms-mcp"),
        )
        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", return_value="0.4.1"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=pip_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
            patch("gms_mcp.upgrade.subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            stuck_pip = upgrade.run_upgrade()
            self.assertFalse(stuck_pip["ok"])
            self.assertFalse(stuck_pip["upgraded"])
            self.assertIn("remained at 0.4.1", stuck_pip["message"])

        up_to_date = {
            "status": "ok",
            "update_available": False,
            "current_version": "0.5.0",
            "latest_version": "0.5.0",
        }
        with (
            patch.object(upgrade.sys, "platform", "linux"),
            patch("gms_mcp.upgrade.get_current_version", return_value="0.5.0"),
            patch("gms_mcp.upgrade.detect_install_method", return_value=pip_plan),
            patch("gms_mcp.upgrade.check_for_updates", return_value=up_to_date),
            patch("gms_mcp.upgrade.subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            forced_noop = upgrade.run_upgrade(force=True)
            self.assertTrue(forced_noop["ok"])
            self.assertFalse(forced_noop["upgraded"])
            self.assertIn("remained at 0.5.0", forced_noop["message"])

    def test_read_installed_version_from_tool_dir(self):
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        with tempfile.TemporaryDirectory() as tmpdir:
            tool_dir = Path(tmpdir) / "uv" / "tools" / "gms-mcp"
            meta = tool_dir / "lib" / "python3.12" / "site-packages" / "gms_mcp-0.5.0.dist-info" / "METADATA"
            meta.parent.mkdir(parents=True)
            meta.write_text("Metadata-Version: 2.4\nName: gms-mcp\nVersion: 0.5.0\n", encoding="utf-8")
            plan = InstallMethod(
                method="uv-tool",
                command="uv tool upgrade gms-mcp",
                argv=("uv", "tool", "upgrade", "gms-mcp"),
                tool_dir=str(tool_dir),
            )
            self.assertEqual(upgrade._get_installed_version_after_upgrade(plan), "0.5.0")

    def test_windows_upgrade_schedules_detached_handoff_and_handles_missing_powershell(self):
        import base64
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        outdated = {
            "status": "warn",
            "update_available": True,
            "current_version": "0.8.0",
            "latest_version": "0.8.1",
        }
        uv_plan = InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", "gms-mcp"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_ps = Path(tmpdir) / "powershell.exe"
            fake_ps.write_bytes(b"")
            with (
                patch.object(upgrade.sys, "platform", "win32"),
                patch("gms_mcp.upgrade.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.upgrade.get_current_version", return_value="0.8.0"),
                patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
                patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
                patch("gms_mcp.upgrade.which_without_cwd", return_value=r"C:\Users\dev\.local\bin\uv.exe"),
                patch("gms_mcp.upgrade._resolve_windows_powershell", return_value=str(fake_ps)),
                patch("gms_mcp.upgrade.subprocess.Popen", return_value=MagicMock(pid=4321)) as popen,
                patch("gms_mcp.upgrade.subprocess.run") as subproc,
            ):
                scheduled = upgrade.run_upgrade()

            self.assertTrue(scheduled["ok"])
            self.assertFalse(scheduled["upgraded"])
            self.assertTrue(scheduled["scheduled"])
            self.assertEqual(scheduled["helper_pid"], 4321)
            self.assertTrue(scheduled["log_file"].endswith("upgrade.log"))
            self.assertIn("Scheduled Windows upgrade", scheduled["message"])
            subproc.assert_not_called()
            popen.assert_called_once()
            cmd = popen.call_args.args[0]
            self.assertEqual(cmd[0], str(fake_ps))
            self.assertEqual(cmd[1:4], ["-NoProfile", "-NonInteractive", "-EncodedCommand"])
            decoded_script = base64.b64decode(cmd[4]).decode("utf-16-le")
            self.assertIn("Get-Process", decoded_script)
            self.assertIn("'gms', 'gms-mcp', 'gms-mcp-init'", decoded_script)
            self.assertIn("$spec = $specJson | ConvertFrom-Json", decoded_script)
            self.assertIn("EXIT_CODE=$LASTEXITCODE", decoded_script)
            self.assertTrue(popen.call_args.kwargs["creationflags"] & 0x01000000)
            self.assertEqual(Path(popen.call_args.kwargs["cwd"]), Path(tmpdir) / ".gms-mcp" / "doctor")

            # Dry-run never spawns the detached helper.
            with (
                patch.object(upgrade.sys, "platform", "win32"),
                patch("gms_mcp.upgrade.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.upgrade.get_current_version", return_value="0.8.0"),
                patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
                patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
                patch("gms_mcp.upgrade.which_without_cwd", return_value=r"C:\Users\dev\.local\bin\uv.exe"),
                patch("gms_mcp.upgrade.subprocess.Popen") as popen_dry,
            ):
                dry = upgrade.run_upgrade(dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertFalse(dry.get("scheduled", False))
            popen_dry.assert_not_called()

            # Missing PowerShell surfaces a clear fallback error.
            with (
                patch.object(upgrade.sys, "platform", "win32"),
                patch("gms_mcp.upgrade.Path.home", return_value=Path(tmpdir)),
                patch("gms_mcp.upgrade.get_current_version", return_value="0.8.0"),
                patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
                patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
                patch("gms_mcp.upgrade.which_without_cwd", return_value=r"C:\Users\dev\.local\bin\uv.exe"),
                patch("gms_mcp.upgrade._resolve_windows_powershell", return_value=None),
            ):
                missing = upgrade.run_upgrade()
            self.assertFalse(missing["ok"])
            self.assertIn("PowerShell", missing["message"])
            self.assertIn("uv tool upgrade gms-mcp", missing["message"])

    def test_windows_upgrade_rejects_relative_systemroot_and_symlinked_log_paths(self):
        from gms_mcp import upgrade
        from gms_mcp.update_notifier import InstallMethod

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            planted = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            planted.parent.mkdir(parents=True)
            planted.write_bytes(b"")

            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                with (
                    patch.dict(os.environ, {"SystemRoot": ".", "WINDIR": "."}, clear=False),
                    patch("gms_mcp.upgrade.which_without_cwd", return_value=None),
                ):
                    self.assertIsNone(upgrade._resolve_windows_powershell())
            finally:
                os.chdir(old_cwd)

            if os.name != "nt":
                real_dir = root / "real_sys" / "System32" / "WindowsPowerShell" / "v1.0"
                real_dir.mkdir(parents=True)
                target_bin = root / "target_ps.exe"
                target_bin.write_bytes(b"")
                os.symlink(target_bin, real_dir / "powershell.exe")
                with (
                    patch.dict(os.environ, {"SystemRoot": str(root / "real_sys")}, clear=False),
                    patch("gms_mcp.upgrade.which_without_cwd", return_value=None),
                ):
                    self.assertIsNone(upgrade._resolve_windows_powershell())

                home = root / "home"
                doctor_dir = home / ".gms-mcp" / "doctor"
                doctor_dir.mkdir(parents=True)
                os.chmod(doctor_dir, 0o700)
                outside = root / "outside.txt"
                outside.write_text("keep", encoding="utf-8")
                os.symlink(outside, doctor_dir / "upgrade.log")

                uv_plan = InstallMethod(
                    method="uv-tool",
                    command="uv tool upgrade gms-mcp",
                    argv=("uv", "tool", "upgrade", "gms-mcp"),
                )
                outdated = {
                    "status": "warn",
                    "update_available": True,
                    "current_version": "0.8.0",
                    "latest_version": "0.8.1",
                }
                with (
                    patch.object(upgrade.sys, "platform", "win32"),
                    patch("gms_mcp.upgrade.Path.home", return_value=home),
                    patch("gms_mcp.upgrade.get_current_version", return_value="0.8.0"),
                    patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
                    patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
                    patch("gms_mcp.upgrade.which_without_cwd", return_value="/usr/bin/uv"),
                    patch("gms_mcp.upgrade._resolve_windows_powershell", return_value="/bin/echo"),
                    patch("gms_mcp.upgrade.subprocess.Popen") as popen,
                ):
                    blocked = upgrade.run_upgrade()
                self.assertFalse(blocked["ok"])
                self.assertIn("unsafe Windows upgrade log path", blocked["error"])
                popen.assert_not_called()

                home2 = root / "home2"
                (home2 / ".gms-mcp").mkdir(parents=True)
                outside_dir = root / "outside_dir"
                outside_dir.mkdir()
                os.symlink(outside_dir, home2 / ".gms-mcp" / "doctor")
                with (
                    patch.object(upgrade.sys, "platform", "win32"),
                    patch("gms_mcp.upgrade.Path.home", return_value=home2),
                    patch("gms_mcp.upgrade.get_current_version", return_value="0.8.0"),
                    patch("gms_mcp.upgrade.detect_install_method", return_value=uv_plan),
                    patch("gms_mcp.upgrade.check_for_updates", return_value=outdated),
                    patch("gms_mcp.upgrade.which_without_cwd", return_value="/usr/bin/uv"),
                    patch("gms_mcp.upgrade._resolve_windows_powershell", return_value="/bin/echo"),
                    patch("gms_mcp.upgrade.subprocess.Popen") as popen_dir,
                ):
                    blocked_dir = upgrade.run_upgrade()
                self.assertFalse(blocked_dir["ok"])
                popen_dir.assert_not_called()

    def test_gms_cli_prints_stderr_notice_and_supports_upgrade_command(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from gms_helpers import gms

        with (
            patch.object(gms.sys, "argv", ["gms", "upgrade", "--dry-run"]),
            patch("gms_mcp.upgrade.run_upgrade", return_value={"ok": True, "message": "[DRY-RUN] upgrade"}),
        ):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertTrue(gms.main())
            self.assertIn("[DRY-RUN] upgrade", out.getvalue())
            self.assertEqual(err.getvalue(), "")

        with (
            patch.object(gms.sys, "argv", ["gms", "skills", "list"]),
            patch("gms_helpers.gms.handle_skills_list", return_value=True),
            patch(
                "gms_mcp.update_notifier.get_cli_update_notice",
                return_value="[gms-mcp] Update available: 0.0.20 -> 0.0.42.",
            ),
        ):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertTrue(gms.main())
            self.assertIn("0.0.20 -> 0.0.42", err.getvalue())

        with (
            patch.object(gms.sys, "argv", ["gms", "skills", "list", "--json"]),
            patch("gms_helpers.gms.handle_skills_list", return_value={"ok": True}),
            patch("gms_mcp.update_notifier.get_cli_update_notice") as notice_fn,
        ):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertTrue(gms.main())
            notice_fn.assert_not_called()
            self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
