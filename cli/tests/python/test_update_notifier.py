import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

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


if __name__ == "__main__":
    unittest.main()
