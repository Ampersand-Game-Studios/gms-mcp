import unittest
import os
import json
import shutil
import subprocess
import tempfile
import io
import sys
from contextlib import redirect_stdout, contextmanager
from pathlib import Path
from unittest.mock import patch
from gms_mcp.install import main
from gms_mcp.install_support.client_configs import (
    _build_codex_env,
    _collect_antigravity_check_state,
    _collect_codex_check_state,
    _generate_antigravity_config,
    _generate_claude_code_plugin,
    _generate_codex_config,
    _make_antigravity_server_config,
    _make_claude_code_mcp_config,
    _make_claude_code_plugin_manifest,
    _make_codex_mcp_config,
    _make_codex_toml_value,
    _parse_toml_or_raise,
    _render_codex_privacy_safe_preview,
    _toml_parser,
    _upsert_codex_server_config,
    _validate_codex_sections,
)
from gms_mcp.install_support.common import (
    _make_server_config,
    _resolve_antigravity_config_path,
    _resolve_python_command,
    _workspace_folder_var,
)


@contextmanager
def temporary_home(home_dir: Path):
    """Temporarily point home-directory env vars at a test location."""
    keys = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
    previous = {key: os.environ.get(key) for key in keys}
    home_str = str(home_dir)
    os.environ["HOME"] = home_str
    os.environ["USERPROFILE"] = home_str
    drive, tail = os.path.splitdrive(home_str)
    if drive:
        os.environ["HOMEDRIVE"] = drive
    if tail:
        os.environ["HOMEPATH"] = tail
    try:
        yield
    finally:
        for key, val in previous.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def test_module_launcher_enables_safe_path():
    from gms_mcp.install_support.common import _resolve_launcher

    command, args = _resolve_launcher(mode="python-module", python_command=sys.executable)
    assert command
    assert args == ["-P", "-m", "gms_mcp.bootstrap_server"]


def test_uvx_launcher_resolution_and_codex_setup():
    from gms_mcp.install_support.common import _resolve_launcher

    with patch("gms_mcp.install_support.common.which_without_cwd", return_value="/opt/homebrew/bin/uvx"):
        command, args = _resolve_launcher(mode="uvx", python_command=sys.executable)
    assert command == "/opt/homebrew/bin/uvx"
    assert args == ["--refresh-package", "gms-mcp", "gms-mcp"]

    with patch("gms_mcp.install_support.common.which_without_cwd", return_value=None):
        try:
            _resolve_launcher(mode="uvx", python_command=sys.executable)
        except ValueError as exc:
            assert "uvx" in str(exc)
        else:
            raise AssertionError("Expected ValueError when uvx is missing")

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "demo.yyp").write_text("{}", encoding="utf-8")
        codex_path = workspace / ".codex" / "config.toml"
        with (
            temporary_home(workspace / "home"),
            patch("gms_mcp.install_support.common.which_without_cwd", return_value="/opt/homebrew/bin/uvx"),
        ):
            dry_out = io.StringIO()
            with redirect_stdout(dry_out):
                rc_dry = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--client",
                        "codex",
                        "--scope",
                        "workspace",
                        "--action",
                        "setup",
                        "--config-path",
                        ".codex/config.toml",
                        "--mode",
                        "uvx",
                        "--dry-run",
                        "--non-interactive",
                        "--no-star-ask",
                    ]
                )
            assert rc_dry == 0
            assert not codex_path.exists()
            assert "--refresh-package" in dry_out.getvalue()

            rc_write = main(
                [
                    "--workspace-root",
                    str(workspace),
                    "--client",
                    "codex",
                    "--scope",
                    "workspace",
                    "--action",
                    "setup",
                    "--config-path",
                    ".codex/config.toml",
                    "--mode",
                    "uvx",
                    "--non-interactive",
                    "--no-star-ask",
                ]
            )
            assert rc_write == 0
            assert codex_path.exists()
            written = codex_path.read_text(encoding="utf-8")
            assert 'command = "/opt/homebrew/bin/uvx"' in written
            assert 'args = ["--refresh-package", "gms-mcp", "gms-mcp"]' in written

            check_out = io.StringIO()
            with redirect_stdout(check_out):
                rc_check = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--client",
                        "codex",
                        "--scope",
                        "workspace",
                        "--action",
                        "check-json",
                        "--config-path",
                        ".codex/config.toml",
                        "--non-interactive",
                    ]
                )
            assert rc_check == 0
            payload = json.loads(check_out.getvalue())
            assert payload["ready"] is True
            assert payload["active"]["entry"]["args"] == ["--refresh-package", "gms-mcp", "gms-mcp"]


class TestInstallAutodetect(unittest.TestCase):
    def test_make_server_config_autodetect(self):
        # Set some environment variables to detect
        os.environ["GMS_MCP_GMS_PATH"] = "C:\\path\\to\\gms.exe"
        os.environ["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"] = "60"
        os.environ["GMS_MCP_ENABLE_DIRECT"] = "1"
        os.environ["GMS_MCP_IGOR_PROCESSOR_COUNT"] = "2"

        try:
            config = _make_server_config(
                client="cursor",
                server_name="gms-test",
                command="gms-mcp",
                args=[],
                gm_project_root_rel_posix="gamemaker",
            )

            env = config["mcpServers"]["gms-test"]["env"]

            self.assertNotIn("GMS_MCP_GMS_PATH", env)
            self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "60")
            self.assertEqual(env["GMS_MCP_ENABLE_DIRECT"], "1")
            self.assertEqual(env["GMS_MCP_IGOR_PROCESSOR_COUNT"], "2")
            self.assertEqual(env["GM_PROJECT_ROOT"], "${workspaceFolder}/gamemaker")

        finally:
            # Clean up env vars
            for var in [
                "GMS_MCP_GMS_PATH",
                "GMS_MCP_DEFAULT_TIMEOUT_SECONDS",
                "GMS_MCP_ENABLE_DIRECT",
                "GMS_MCP_IGOR_PROCESSOR_COUNT",
            ]:
                if var in os.environ:
                    del os.environ[var]

    def test_make_server_config_no_autodetect(self):
        # Ensure they AREN'T set
        for var in [
            "GMS_MCP_GMS_PATH",
            "GMS_MCP_DEFAULT_TIMEOUT_SECONDS",
            "GMS_MCP_ENABLE_DIRECT",
            "GMS_MCP_IGOR_PROCESSOR_COUNT",
        ]:
            if var in os.environ:
                del os.environ[var]

        config = _make_server_config(
            client="cursor", server_name="gms-test", command="gms-mcp", args=[], gm_project_root_rel_posix=None
        )

        env = config["mcpServers"]["gms-test"]["env"]

        self.assertNotIn("GMS_MCP_GMS_PATH", env)
        self.assertNotIn("GMS_MCP_DEFAULT_TIMEOUT_SECONDS", env)
        self.assertNotIn("GMS_MCP_ENABLE_DIRECT", env)
        self.assertNotIn("GMS_MCP_IGOR_PROCESSOR_COUNT", env)
        self.assertEqual(env["GM_PROJECT_ROOT"], "${workspaceFolder}")

    def test_main_help_includes_star_footer(self):
        buffer = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            with redirect_stdout(buffer):
                main(["--help"])

        output = buffer.getvalue()
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("Project:", output)
        self.assertIn("star the repo on GitHub", output)

    def test_main_setup_passes_no_star_flag_to_cta_helper(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()

            with patch("gms_mcp.install.maybe_print_star_cta", return_value=False) as mock_cta:
                ret = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--cursor",
                        "--no-star-ask",
                    ]
                )

        self.assertEqual(ret, 0)
        mock_cta.assert_called_once()
        self.assertTrue(mock_cta.call_args.kwargs["no_star_ask"])

    def test_main_interactive_setup_prompts_for_telemetry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            fake_stdin = type("FakeStdin", (), {"isatty": lambda self: True})()

            with (
                temporary_home(home_dir),
                patch.dict(
                    os.environ,
                    {"PYTEST_CURRENT_TEST": "", "GMS_TEST_SUITE": "", "CI": "", "GITHUB_ACTIONS": ""},
                    clear=False,
                ),
                patch.object(sys, "stdin", fake_stdin),
                patch(
                    "builtins.input",
                    return_value="n",
                ) as input_mock,
                patch("gms_mcp.install.maybe_print_star_cta", return_value=False),
                redirect_stdout(io.StringIO()),
            ):
                ret = main(["--workspace-root", str(workspace), "--cursor", "--skip-config"])

            self.assertEqual(ret, 0)
            self.assertEqual(input_mock.call_count, 1)
            telemetry_config = home_dir / ".gms-mcp" / "telemetry.json"
            self.assertTrue(telemetry_config.exists())
            payload = json.loads(telemetry_config.read_text(encoding="utf-8"))
            self.assertEqual(payload["consent"], "disabled")

    def test_main_codex_check_does_not_prompt_for_telemetry(self):
        if _toml_parser is None:
            self.skipTest("TOML parser unavailable in this runtime.")
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            local_codex = workspace / ".codex" / "config.toml"
            local_codex.parent.mkdir(parents=True, exist_ok=True)
            local_codex.write_text(
                "\n".join(
                    [
                        "[mcp_servers.gms-check]",
                        'command = "gms-mcp"',
                        "args = []",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            home_dir = Path(tmpdir) / "home"
            fake_stdin = type("FakeStdin", (), {"isatty": lambda self: True})()

            with (
                temporary_home(home_dir),
                patch.dict(
                    os.environ,
                    {"PYTEST_CURRENT_TEST": "", "GMS_TEST_SUITE": "", "CI": "", "GITHUB_ACTIONS": ""},
                    clear=False,
                ),
                patch.object(sys, "stdin", fake_stdin),
                patch(
                    "builtins.input",
                    side_effect=AssertionError("telemetry prompt should not run"),
                ),
                redirect_stdout(io.StringIO()),
            ):
                ret = main(["--workspace-root", str(workspace), "--server-name", "gms-check", "--codex-check"])

            self.assertEqual(ret, 0)
            self.assertFalse((home_dir / ".gms-mcp" / "telemetry.json").exists())


class TestClaudeCodeSupport(unittest.TestCase):
    """Tests for Claude Code plugin generation."""

    def _require_toml_parser(self):
        if _toml_parser is None:
            self.skipTest("TOML parser unavailable in this runtime.")

    def test_workspace_folder_var_by_client(self):
        """Each client maps to its expected workspace folder variable."""
        expected_by_client = [
            ("cursor", "${workspaceFolder}"),
            ("vscode", "${workspaceFolder}"),
            ("openclaw", "${workspaceFolder}"),
            ("antigravity", "${workspaceFolder}"),
            ("claude-code", "${CLAUDE_PROJECT_DIR:-.}"),
            ("claude-code-global", "${CLAUDE_PROJECT_DIR:-.}"),
        ]
        for client, expected in expected_by_client:
            with self.subTest(client=client):
                self.assertEqual(_workspace_folder_var(client), expected)

    def test_make_claude_code_plugin_manifest_structure(self):
        """Plugin manifest should have required fields."""
        manifest = _make_claude_code_plugin_manifest()

        self.assertIn("name", manifest)
        self.assertEqual(manifest["name"], "gms-mcp")
        self.assertIn("description", manifest)
        self.assertNotIn("version", manifest)
        self.assertNotIn("mcpServers", manifest)
        self.assertIn("author", manifest)
        self.assertIn("name", manifest["author"])
        self.assertIn("repository", manifest)
        self.assertIn("license", manifest)
        self.assertIn("keywords", manifest)
        self.assertIsInstance(manifest["keywords"], list)

    def test_make_claude_code_mcp_config_structure(self):
        """MCP config should have correct structure with CLAUDE_PROJECT_DIR."""
        config = _make_claude_code_mcp_config(
            server_name="gms",
            command="gms-mcp",
            args=[],
        )

        self.assertEqual(set(config), {"mcpServers"})
        self.assertIn("gms", config["mcpServers"])
        server = config["mcpServers"]["gms"]
        self.assertEqual(server["command"], "gms-mcp")
        self.assertEqual(server["args"], [])
        self.assertIn("env", server)
        self.assertEqual(server["env"]["GM_PROJECT_ROOT"], "${CLAUDE_PROJECT_DIR:-.}")
        self.assertEqual(server["env"]["PYTHONUNBUFFERED"], "1")

    def test_make_claude_code_mcp_config_custom_server_name(self):
        """MCP config should use custom server name."""
        config = _make_claude_code_mcp_config(
            server_name="custom-gms",
            command="python",
            args=["-m", "gms_mcp.bootstrap_server"],
        )

        self.assertIn("custom-gms", config["mcpServers"])
        self.assertNotIn("gms", config["mcpServers"])
        server = config["mcpServers"]["custom-gms"]
        self.assertEqual(server["command"], "python")
        self.assertEqual(server["args"], ["-m", "gms_mcp.bootstrap_server"])

    def test_make_claude_code_mcp_config_env_autodetect(self):
        """MCP config should include detected environment variables."""
        os.environ["GMS_MCP_GMS_PATH"] = "/path/to/gms"
        os.environ["GMS_MCP_ENABLE_DIRECT"] = "1"

        try:
            config = _make_claude_code_mcp_config(
                server_name="gms",
                command="gms-mcp",
                args=[],
            )

            env = config["mcpServers"]["gms"]["env"]
            self.assertNotIn("GMS_MCP_GMS_PATH", env)
            self.assertEqual(env["GMS_MCP_ENABLE_DIRECT"], "1")
        finally:
            del os.environ["GMS_MCP_GMS_PATH"]
            del os.environ["GMS_MCP_ENABLE_DIRECT"]

    def test_make_codex_mcp_config_structure(self):
        """Codex config should produce a valid TOML block."""
        workspace_root = Path("/tmp/workspace")
        config = _make_codex_mcp_config(
            server_name="gms-codex",
            command="gms-mcp",
            args=[],
            gm_project_root=None,
            workspace_root=workspace_root,
        )

        self.assertIn("[mcp_servers.gms-codex]", config)
        self.assertIn('command = "gms-mcp"', config)
        self.assertIn(
            f"GM_PROJECT_ROOT = {_make_codex_toml_value('.')}",
            config,
        )
        self.assertIn("[mcp_servers.gms-codex.env]", config)

    def test_make_codex_mcp_config_env_autodetect(self):
        """Codex config should include detected environment variables."""
        os.environ["GMS_MCP_GMS_PATH"] = "/path/to/gms"
        os.environ["GMS_MCP_ENABLE_DIRECT"] = "1"
        gm_root = Path("/tmp/workspace/gamemaker")
        workspace_root = Path("/tmp/workspace")

        try:
            config = _make_codex_mcp_config(
                server_name="gms",
                command="gms-mcp",
                args=[],
                gm_project_root=gm_root,
                workspace_root=workspace_root,
            )
            self.assertNotIn("GMS_MCP_GMS_PATH", config)
            self.assertIn('GMS_MCP_ENABLE_DIRECT = "1"', config)
            self.assertIn(
                f"GM_PROJECT_ROOT = {_make_codex_toml_value('gamemaker')}",
                config,
            )
        finally:
            del os.environ["GMS_MCP_GMS_PATH"]
            del os.environ["GMS_MCP_ENABLE_DIRECT"]

    def test_resolve_python_command_prefers_working_fallback(self):
        """Resolver should return a runnable fallback when requested interpreter is missing."""
        resolved = _resolve_python_command("python-nonexistent-for-test")
        self.assertTrue(isinstance(resolved, str) and len(resolved) > 0)

    def test_build_codex_toml_value(self):
        """Serializer should produce TOML-compatible scalar output."""
        self.assertEqual(_make_codex_toml_value(True), "true")
        self.assertEqual(_make_codex_toml_value(False), "false")
        self.assertEqual(_make_codex_toml_value(7), "7")
        self.assertEqual(_make_codex_toml_value(3.5), "3.5")
        self.assertEqual(_make_codex_toml_value("value"), '"value"')
        self.assertEqual(_make_codex_toml_value(["a", "b"]), '["a", "b"]')

    def test_build_codex_env(self):
        """Codex env helper should include defaults plus overrides."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "game"
            gm_project.mkdir()
            os.environ["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"] = "45"
            try:
                env = _build_codex_env(gm_project_root=gm_project, workspace_root=workspace)
                self.assertEqual(env["GM_PROJECT_ROOT"], "game")
                self.assertEqual(env["PYTHONUNBUFFERED"], "1")
                self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "45")
            finally:
                del os.environ["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"]

    def test_build_codex_env_rejects_project_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "workspace"
            workspace.mkdir()
            with self.assertRaisesRegex(ValueError, "must be inside the workspace"):
                _build_codex_env(gm_project_root=root / "external", workspace_root=workspace)

    def test_resolve_antigravity_config_path_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                resolved = _resolve_antigravity_config_path(None)
            self.assertEqual(
                resolved,
                home_dir / ".gemini" / "antigravity" / "mcp_config.json",
            )

    def test_make_antigravity_server_config_safe_profile(self):
        workspace_root = Path("/tmp/workspace")
        gm_root = workspace_root / "gamemaker"
        config = _make_antigravity_server_config(
            server_name="gms",
            command="gms-mcp",
            args=[],
            workspace_root=workspace_root,
            gm_project_root=gm_root,
            safe_profile=True,
        )
        entry = config["mcpServers"]["gms"]
        self.assertNotIn("cwd", entry)
        env = entry["env"]
        self.assertEqual(env["GM_PROJECT_ROOT"], str(gm_root))
        self.assertEqual(env["PYTHONUNBUFFERED"], "1")
        self.assertEqual(env["GMS_MCP_ENABLE_DIRECT"], "0")
        self.assertEqual(env["GMS_MCP_REQUIRE_DRY_RUN"], "1")
        self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "600")

    def test_generate_antigravity_config_merges_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()
            config_path = workspace / "antigravity.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "existing": {
                                "command": "existing-cmd",
                                "args": [],
                                "env": {"GM_PROJECT_ROOT": "/tmp"},
                            }
                        }
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            before_text = config_path.read_text(encoding="utf-8")

            path, _, merged, backup = _generate_antigravity_config(
                workspace_root=workspace,
                output_path=config_path,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                gm_project_root=gm_project,
                safe_profile=True,
                dry_run=False,
            )

            self.assertEqual(path, config_path)
            self.assertIsNotNone(backup)
            self.assertTrue(backup.exists())
            self.assertEqual(backup.read_text(encoding="utf-8"), before_text)
            self.assertIn("existing", merged["mcpServers"])
            self.assertIn("gms", merged["mcpServers"])
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("existing", on_disk["mcpServers"])
            self.assertIn("gms", on_disk["mcpServers"])

    def test_collect_antigravity_check_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "antigravity.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "gms-check": {
                                "command": "gms-mcp",
                                "args": [],
                                "env": {
                                    "GM_PROJECT_ROOT": "/tmp/workspace",
                                    "PYTHONUNBUFFERED": "1",
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            state = _collect_antigravity_check_state(
                config_path=config_path,
                server_name="gms-check",
            )
            self.assertTrue(state["config"]["exists"])
            self.assertEqual(state["config"]["entry"]["command"], "gms-mcp")

    def test_generate_codex_config_dry_run(self):
        """Dry run should not create files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()

            path, payload, merged = _generate_codex_config(
                workspace_root=workspace,
                output_path=workspace / ".codex" / "config.toml",
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                gm_project_root=gm_project,
                dry_run=True,
            )

            self.assertEqual(path, workspace / ".codex" / "config.toml")
            self.assertIn("[mcp_servers.gms]", payload)
            self.assertIn("[mcp_servers.gms]", merged)
            self.assertFalse(path.exists())

    def test_generate_codex_config_writes_file(self):
        """Real run should write the config payload."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()

            path, payload, merged = _generate_codex_config(
                workspace_root=workspace,
                output_path=workspace / ".codex" / "config.toml",
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                gm_project_root=gm_project,
                dry_run=False,
            )

            self.assertTrue(path.exists())
            on_disk = path.read_text(encoding="utf-8")
            self.assertEqual(payload + "\n", on_disk)
            self.assertEqual(on_disk, merged)

    def test_upsert_codex_server_config(self):
        """Merging should preserve unrelated sections and replace matching server blocks."""
        existing = "\n".join(
            [
                "[mcp_servers.other]",
                'command = "old"',
                "",
                "[mcp_servers.other.env]",
                'VALUE = "old"',
                "",
                "[mcp_servers.shared]",
                'command = "shared"',
                "",
                "[mcp_servers.shared.env]",
            ]
        )

        replacement = "\n".join(
            [
                "[mcp_servers.shared]",
                'command = "gms-mcp"',
                "args = []",
                "",
                "[mcp_servers.shared.env]",
                'GM_PROJECT_ROOT = "/workspace"',
            ]
        )

        merged = _upsert_codex_server_config(
            existing_text=existing,
            server_name="shared",
            server_block=replacement,
        )

        # Existing unrelated server remains.
        self.assertIn("[mcp_servers.other]", merged)
        self.assertIn('command = "old"', merged)
        # Server block replaced.
        first = merged.find("[mcp_servers.shared]")
        self.assertNotEqual(first, -1)
        after_shared = merged[first : merged.find("[mcp_servers", first + 1)]
        self.assertNotIn('command = "old"', after_shared)
        self.assertIn('command = "gms-mcp"', merged)
        self.assertIn('GM_PROJECT_ROOT = "/workspace"', merged)

    def test_generate_codex_config_merge_existing_file(self):
        """Existing workspace config entries should be preserved when writing Codex config."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()
            config_path = workspace / ".codex" / "config.toml"
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(
                "\n".join(
                    [
                        "[mcp_servers.other]",
                        'command = "old"',
                        "",
                        "[mcp_servers.other.env]",
                        'VALUE = "test"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            path, payload, _ = _generate_codex_config(
                workspace_root=workspace,
                output_path=config_path,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                gm_project_root=gm_project,
                dry_run=False,
            )

            on_disk = path.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other]", on_disk)
            self.assertIn("[mcp_servers.gms]", on_disk)
            self.assertEqual(on_disk.count("[mcp_servers.gms]"), 1)
            self.assertIn(payload, on_disk)

    def test_generate_codex_config_invalid_existing_toml_raises(self):
        """Malformed existing TOML should fail fast before merge/write."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()
            config_path = workspace / ".codex" / "config.toml"
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(
                "\n".join(
                    [
                        "[mcp_servers.other]",
                        'command = "broken',
                    ]
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                _generate_codex_config(
                    workspace_root=workspace,
                    output_path=config_path,
                    server_name="gms",
                    command="gms-mcp",
                    args_prefix=[],
                    gm_project_root=gm_project,
                    dry_run=True,
                )

    def test_generate_codex_config_global_excludes_project_root(self):
        """Global mode payload should not include a fixed GM_PROJECT_ROOT."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            gm_project = workspace / "gamemaker"
            gm_project.mkdir()
            path, payload, _ = _generate_codex_config(
                workspace_root=workspace,
                output_path=workspace / ".codex" / "config.toml",
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                gm_project_root=gm_project,
                dry_run=False,
                include_project_root=False,
            )

            on_disk = path.read_text(encoding="utf-8")
            self.assertNotIn("GM_PROJECT_ROOT", on_disk)
            self.assertIn("[mcp_servers.gms]", on_disk)
            self.assertIn('"gms-mcp"', on_disk)

    def test_parse_toml_or_raise_and_validate_sections(self):
        """TOML parser + section validator should accept well-formed mcp sections."""
        self._require_toml_parser()
        text = "\n".join(
            [
                "[mcp_servers.gms]",
                'command = "gms-mcp"',
                "args = []",
                "",
                "[mcp_servers.gms.env]",
                'PYTHONUNBUFFERED = "1"',
            ]
        )
        parsed = _parse_toml_or_raise(text=text, source_label="inline")
        _validate_codex_sections(parsed=parsed, source_label="inline", server_name="gms")

    def test_collect_codex_check_state_prefers_workspace_entry(self):
        """Codex check state should prefer workspace entry over global entry."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                local_codex = workspace / ".codex" / "config.toml"
                local_codex.parent.mkdir(parents=True, exist_ok=True)
                local_codex.write_text(
                    "\n".join(
                        [
                            "[mcp_servers.gms-check]",
                            'command = "local-cmd"',
                            "args = []",
                            "",
                            "[mcp_servers.gms-check.env]",
                            'PYTHONUNBUFFERED = "1"',
                            'API_TOKEN = "super-secret"',
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                global_codex = home_dir / ".codex" / "config.toml"
                global_codex.parent.mkdir(parents=True, exist_ok=True)
                global_codex.write_text(
                    "\n".join(
                        [
                            "[mcp_servers.gms-check]",
                            'command = "global-cmd"',
                            "args = []",
                            "",
                            "[mcp_servers.gms-check.env]",
                            'PYTHONUNBUFFERED = "1"',
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                state = _collect_codex_check_state(workspace_root=workspace, server_name="gms-check")

            self.assertEqual(state["active"]["scope"], "workspace")
            self.assertEqual(state["active"]["entry"]["command"], "local-cmd")
            self.assertEqual(state["active"]["entry"]["env"]["API_TOKEN"], "***REDACTED***")
            self.assertTrue(state["workspace"]["exists"])
            self.assertTrue(state["global"]["exists"])

    def test_main_codex_dry_run(self):
        """CLI dry-run for --codex reports payload and does not write files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            buffer = io.StringIO()

            with redirect_stdout(buffer):
                ret = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--codex",
                        "--server-name",
                        "gms-codex",
                        "--dry-run",
                    ]
                )

            output = buffer.getvalue()
            self.assertEqual(ret, 0)
            self.assertIn("[DRY-RUN] Codex config would be written to:", output)
            self.assertIn('"GM_PROJECT_ROOT": "."', output)
            self.assertNotIn(f'GM_PROJECT_ROOT = "{workspace}"', output)
            self.assertNotIn(str(workspace), output)
            self.assertFalse((workspace / ".codex" / "config.toml").exists())

    def test_main_openclaw_dry_run(self):
        """CLI dry-run for --openclaw reports target path and does not write files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            buffer = io.StringIO()

            with redirect_stdout(buffer):
                ret = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--openclaw",
                        "--dry-run",
                    ]
                )

            output = buffer.getvalue()
            self.assertEqual(ret, 0)
            self.assertIn("openclaw.mcp.json", output)
            self.assertFalse((workspace / "mcp-configs" / "openclaw.mcp.json").exists())

    def test_main_antigravity_setup_writes_global_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--antigravity-setup",
                            "--server-name",
                            "gms-ag",
                        ]
                    )
                output = buffer.getvalue()
                config_path = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
                self.assertEqual(ret, 0)
                self.assertTrue(config_path.exists())
                on_disk = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertIn("gms-ag", on_disk["mcpServers"])
                env = on_disk["mcpServers"]["gms-ag"]["env"]
                self.assertEqual(env["GMS_MCP_ENABLE_DIRECT"], "0")
                self.assertEqual(env["GMS_MCP_REQUIRE_DRY_RUN"], "1")
                self.assertIn("[INFO] Antigravity config updated:", output)

    def test_main_antigravity_check_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                config_path = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "gms-check": {
                                    "command": "gms-mcp",
                                    "args": [],
                                    "env": {
                                        "GM_PROJECT_ROOT": "/tmp/workspace",
                                        "PYTHONUNBUFFERED": "1",
                                        "EXAMPLE_API_SECRET": "top-secret-value",
                                    },
                                }
                            }
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--server-name",
                            "gms-check",
                            "--antigravity-check",
                        ]
                    )
                output = buffer.getvalue()
                self.assertEqual(ret, 0)
                self.assertIn("[INFO] Antigravity config:", output)
                self.assertIn("[INFO] Ready for Antigravity: yes", output)
                self.assertIn('"EXAMPLE_API_SECRET": "***REDACTED***"', output)
                self.assertNotIn("top-secret-value", output)

    def test_main_antigravity_check_json_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                config_path = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "gms-check-json": {
                                    "command": "gms-mcp",
                                    "args": [],
                                    "env": {
                                        "GM_PROJECT_ROOT": "/tmp/workspace",
                                        "PYTHONUNBUFFERED": "1",
                                        "ANTHROPIC_API_KEY": "super-secret-api-key",
                                    },
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--server-name",
                            "gms-check-json",
                            "--antigravity-check-json",
                        ]
                    )

            self.assertEqual(ret, 0)
            parsed = json.loads(buffer.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertTrue(parsed["ready"])
            self.assertEqual(parsed["config"]["entry"]["command"], "gms-mcp")
            self.assertEqual(parsed["config"]["entry"]["env"]["ANTHROPIC_API_KEY"], "***REDACTED***")
            self.assertEqual(parsed["config"]["entry"]["env"]["PYTHONUNBUFFERED"], "1")

    def test_main_antigravity_app_setup_writes_and_prints_readiness(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--server-name",
                            "gms-app",
                            "--antigravity-app-setup",
                        ]
                    )
                output = buffer.getvalue()

                config_path = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
                self.assertEqual(ret, 0)
                self.assertTrue(config_path.exists())
                self.assertIn("[INFO] Antigravity config updated:", output)
                self.assertIn("[INFO] Antigravity app readiness summary:", output)
                self.assertIn("[INFO] Ready for Antigravity: yes", output)

    def test_main_codex_dry_run_only_prints_final_payloads(self):
        """--codex-dry-run-only should print only redacted target entries."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                global_path = home_dir / ".codex" / "config.toml"
                private_command = (home_dir / "private" / "existing-cmd").as_posix()
                global_path.parent.mkdir(parents=True, exist_ok=True)
                global_path.write_text(
                    "\n".join(
                        [
                            "[mcp_servers.existing]",
                            f'command = "{private_command}"',
                            "",
                            "[mcp_servers.existing.env]",
                            'EXAMPLE_API_SECRET = "existing-private-secret"',
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--server-name",
                            "gms-preview",
                            "--codex-dry-run-only",
                        ]
                    )
                output = buffer.getvalue()
                self.assertEqual(ret, 0)
                self.assertIn("[DRY-RUN] Codex redacted target entry", output)
                self.assertIn("[DRY-RUN] Codex global redacted target entry", output)
                self.assertIn('"gms-preview"', output)
                self.assertNotIn("existing-private-secret", output)
                self.assertNotIn("existing-cmd", output)
                self.assertNotIn(str(home_dir), output)
                self.assertIn("[DRY-RUN] Codex dry-run-only mode complete.", output)
                self.assertFalse((workspace / ".codex" / "config.toml").exists())

    def test_codex_privacy_safe_preview_redacts_secrets_paths_and_unrelated_entries(self):
        merged = "\n".join(
            [
                "[mcp_servers.unrelated]",
                'command = "/Users/example/private-tool"',
                "",
                "[mcp_servers.gms-preview]",
                'command = "/Users/example/bin/gms-mcp"',
                'args = ["--token=private-token", "--project=/Users/example/private/game.yyp"]',
                "",
                "[mcp_servers.gms-preview.env]",
                'EXAMPLE_API_SECRET = "private-secret"',
                'PYTHONUNBUFFERED = "1"',
            ]
        )

        preview = _render_codex_privacy_safe_preview(
            merged_text=merged,
            server_name="gms-preview",
            source_label="test config",
        )
        parsed = json.loads(preview)

        self.assertEqual(set(parsed["mcp_servers"]), {"gms-preview"})
        entry = parsed["mcp_servers"]["gms-preview"]
        self.assertEqual(entry["command"], "<host-path>")
        self.assertEqual(entry["args"], ["--token=***REDACTED***", "--project=<host-path>"])
        self.assertEqual(entry["env"]["EXAMPLE_API_SECRET"], "***REDACTED***")
        self.assertEqual(entry["env"]["PYTHONUNBUFFERED"], "1")

    def test_main_codex_global_merges_into_home(self):
        """--codex-global writes (and merges) the shared ~/.codex/config.toml entry."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                codex_global = home_dir / ".codex" / "config.toml"
                codex_global.parent.mkdir(parents=True, exist_ok=True)
                codex_global.write_text(
                    "\n".join(
                        [
                            "[mcp_servers.other]",
                            'command = "existing"',
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--codex-global",
                            "--server-name",
                            "gms-global",
                        ]
                    )

                self.assertEqual(ret, 0)
                on_disk = codex_global.read_text(encoding="utf-8")
                self.assertIn("[mcp_servers.other]", on_disk)
                self.assertIn("[mcp_servers.gms-global]", on_disk)
                self.assertEqual(on_disk.count("[mcp_servers.gms-global]"), 1)
                self.assertNotIn("GM_PROJECT_ROOT", on_disk)

    def test_main_codex_check_reports_active_entry(self):
        """--codex-check should report paths and the active server source/entry."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            local_codex = workspace / ".codex" / "config.toml"
            local_codex.parent.mkdir(parents=True, exist_ok=True)
            local_codex.write_text(
                "\n".join(
                    [
                        "[mcp_servers.gms-check]",
                        'command = "gms-mcp"',
                        "args = []",
                        "",
                        "[mcp_servers.gms-check.env]",
                        'PYTHONUNBUFFERED = "1"',
                        'EXAMPLE_ACCESS_TOKEN = "codex-secret-token"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                ret = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--server-name",
                        "gms-check",
                        "--codex-check",
                    ]
                )
            output = buffer.getvalue()
            self.assertEqual(ret, 0)
            self.assertIn("[INFO] Codex workspace config:", output)
            self.assertIn("[INFO] Active server entry 'gms-check' source:", output)
            self.assertIn('"command": "gms-mcp"', output)
            self.assertIn('"EXAMPLE_ACCESS_TOKEN": "***REDACTED***"', output)
            self.assertNotIn("codex-secret-token", output)

    def test_main_codex_check_json_reports_active_entry(self):
        """--codex-check-json should return machine-readable active entry details."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "project.yyp").touch()
            local_codex = workspace / ".codex" / "config.toml"
            local_codex.parent.mkdir(parents=True, exist_ok=True)
            local_codex.write_text(
                "\n".join(
                    [
                        "[mcp_servers.gms-check-json]",
                        'command = "gms-mcp"',
                        "args = []",
                        "",
                        "[mcp_servers.gms-check-json.env]",
                        'PYTHONUNBUFFERED = "1"',
                        'EXAMPLE_API_KEY = "codex-secret-key"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                ret = main(
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--server-name",
                        "gms-check-json",
                        "--codex-check-json",
                    ]
                )
            self.assertEqual(ret, 0)
            parsed = json.loads(buffer.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["active"]["scope"], "workspace")
            self.assertEqual(parsed["active"]["entry"]["command"], "gms-mcp")
            self.assertEqual(parsed["active"]["entry"]["env"]["EXAMPLE_API_KEY"], "***REDACTED***")
            self.assertEqual(parsed["active"]["entry"]["env"]["PYTHONUNBUFFERED"], "1")

    def test_main_codex_app_setup_writes_workspace_and_prints_readiness(self):
        """--codex-app-setup should write workspace config, preview global merge, and print readiness."""
        self._require_toml_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            home_dir = Path(tmpdir) / "home"
            with temporary_home(home_dir):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    ret = main(
                        [
                            "--workspace-root",
                            str(workspace),
                            "--non-interactive",
                            "--server-name",
                            "gms-app",
                            "--codex-app-setup",
                        ]
                    )
                output = buffer.getvalue()

            self.assertEqual(ret, 0)
            self.assertTrue((workspace / ".codex" / "config.toml").exists())
            workspace_config = (workspace / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn('GM_PROJECT_ROOT = "."', workspace_config)
            # The relative project root is resolved from the pinned server cwd.
            self.assertIn(f"cwd = {json.dumps(workspace.resolve().as_posix())}", workspace_config)
            self.assertIn("[INFO] Codex config written to:", output)
            self.assertIn("[INFO] Codex app setup global preview target:", output)
            self.assertIn("[INFO] Active server entry 'gms-app' source:", output)
            self.assertIn("[INFO] Codex app readiness summary:", output)
            self.assertIn("[INFO] Ready for Codex app: yes", output)
            self.assertIn("[INFO] Manual local diagnostics: gms-mcp doctor", output)

    def test_generate_claude_code_plugin_dry_run(self):
        """Dry run should not create files but return paths."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_dir = Path(tmpdir) / "test-plugin"

            written = _generate_claude_code_plugin(
                plugin_dir=plugin_dir,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=True,
            )

            # Should return expected paths
            self.assertEqual(len(written), 2)
            self.assertTrue(any(".claude-plugin" in str(p) for p in written))
            self.assertTrue(any(".mcp.json" in str(p) for p in written))

            # But files should NOT exist (dry run)
            self.assertFalse(plugin_dir.exists())

    def test_generate_claude_code_plugin_creates_files(self):
        """Plugin generation should create correct file structure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_dir = Path(tmpdir) / "gms-mcp"

            written = _generate_claude_code_plugin(
                plugin_dir=plugin_dir,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=False,
            )

            # Files should exist
            manifest_path = plugin_dir / ".claude-plugin" / "plugin.json"
            mcp_config_path = plugin_dir / ".mcp.json"

            self.assertTrue(manifest_path.exists())
            self.assertTrue(mcp_config_path.exists())

            # Validate manifest content
            with open(manifest_path) as f:
                manifest = json.load(f)
            self.assertEqual(manifest["name"], "gms-mcp")
            self.assertNotIn("version", manifest)
            self.assertNotIn("mcpServers", manifest)

            # Validate MCP config content
            with open(mcp_config_path) as f:
                mcp_config = json.load(f)
            self.assertEqual(set(mcp_config), {"mcpServers"})
            self.assertIn("gms", mcp_config["mcpServers"])
            self.assertEqual(
                mcp_config["mcpServers"]["gms"]["env"]["GM_PROJECT_ROOT"],
                "${CLAUDE_PROJECT_DIR:-.}",
            )

    def test_repository_claude_plugin_uses_one_mcp_authority(self):
        repo_root = Path(__file__).resolve().parents[3]
        manifest = json.loads((repo_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        marketplace = json.loads((repo_root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        mcp_config = json.loads((repo_root / ".mcp.json").read_text(encoding="utf-8"))

        self.assertNotIn("version", manifest)
        self.assertNotIn("mcpServers", manifest)
        self.assertNotIn("version", marketplace["plugins"][0])
        self.assertEqual(set(mcp_config), {"mcpServers"})
        self.assertIn("gms", mcp_config["mcpServers"])
        self.assertTrue((repo_root / manifest["icon"]).is_file())
        self.assertNotIn("icon", marketplace["plugins"][0])

    def test_generate_claude_code_plugin_with_bundle_assets_copies_hooks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_dir = Path(tmpdir) / "gms-mcp"

            _generate_claude_code_plugin(
                plugin_dir=plugin_dir,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=False,
                include_bundle_assets=True,
            )

            session_start = plugin_dir / "hooks" / "session-start.sh"
            notify_errors = plugin_dir / "hooks" / "notify-errors.sh"
            hooks_manifest = plugin_dir / "hooks" / "hooks.json"
            self.assertTrue(session_start.exists())
            self.assertTrue(notify_errors.exists())
            self.assertTrue(hooks_manifest.exists())
            self.assertIn("gms-mcp doctor --notify", session_start.read_text(encoding="utf-8"))

            config = json.loads(hooks_manifest.read_text(encoding="utf-8"))
            self.assertEqual(set(config), {"description", "hooks"})
            self.assertEqual(set(config["hooks"]), {"SessionStart", "PostToolUse", "PostToolUseFailure"})
            for event_name, groups in config["hooks"].items():
                self.assertIsInstance(groups, list)
                self.assertGreater(len(groups), 0)
                for group in groups:
                    self.assertIsInstance(group.get("matcher"), str)
                    handlers = group.get("hooks")
                    self.assertIsInstance(handlers, list)
                    self.assertGreater(len(handlers), 0)
                    for handler in handlers:
                        self.assertEqual(handler.get("type"), "command")
                        self.assertEqual(handler.get("command"), "bash")
                        self.assertEqual(handler.get("timeout"), 30)
                        args = handler.get("args")
                        self.assertIsInstance(args, list)
                        self.assertEqual(len(args), 1)
                        prefix = "${CLAUDE_PLUGIN_ROOT}/"
                        self.assertTrue(args[0].startswith(prefix))
                        self.assertTrue((plugin_dir / args[0][len(prefix) :]).is_file())

                if event_name in {"PostToolUse", "PostToolUseFailure"}:
                    self.assertIn("gm_run|gm_compile", groups[0]["matcher"])
                    self.assertRegex("mcp__plugin_gms-mcp_gms__gm_compile", groups[0]["matcher"])
                    self.assertRegex("mcp__gms__gm_run", groups[0]["matcher"])
                    self.assertNotRegex("mcp__other__gm_run", groups[0]["matcher"])
                    self.assertNotRegex("mcp__gms__gm_run_status", groups[0]["matcher"])

            bash = shutil.which("bash")
            if bash:
                workspace = Path(tmpdir) / "workspace"
                workspace.mkdir()
                (workspace / "fixture.yyp").write_text("{}\n", encoding="utf-8")
                hook_env = {
                    **os.environ,
                    "PATH": os.pathsep.join(filter(None, [str(Path(bash).parent), "/usr/bin", "/bin"])),
                }
                session_result = subprocess.run(
                    [bash, str(session_start)],
                    cwd=workspace,
                    env=hook_env,
                    input=json.dumps({"hook_event_name": "SessionStart"}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(session_result.returncode, 0, session_result.stderr)
                self.assertIn("GameMaker project detected", session_result.stdout)

                failure_result = subprocess.run(
                    [bash, str(notify_errors)],
                    input=json.dumps(
                        {
                            "hook_event_name": "PostToolUseFailure",
                            "tool_name": "mcp__plugin_gms-mcp_gms__gm_compile",
                            "error": "Compile failed in objects/o_player/Create_0.gml:12",
                        }
                    ),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(failure_result.returncode, 0, failure_result.stderr)
                self.assertIn("Compile issues detected", failure_result.stdout)

    def test_generate_claude_plugin_renders_custom_server_hook_matchers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_dir = Path(tmpdir) / "gms-mcp"
            _generate_claude_code_plugin(
                plugin_dir=plugin_dir,
                server_name="studio-gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=False,
                include_bundle_assets=True,
            )

            hooks = json.loads((plugin_dir / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
            for event_name in ("PostToolUse", "PostToolUseFailure"):
                matcher = hooks[event_name][0]["matcher"]
                self.assertNotIn("gms-mcp_gms__", matcher)
                self.assertRegex("mcp__plugin_gms-mcp_studio-gms__gm_compile", matcher)
                self.assertRegex("mcp__studio-gms__gm_compile", matcher)
                self.assertNotRegex("mcp__gms__gm_compile", matcher)


class TestChecksWithoutInstalledLauncher(unittest.TestCase):
    """Checks read existing configs, so a missing gms-mcp launcher must not block them."""

    def _run(self, argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with (
            patch("gms_mcp.install_support.common.which_without_cwd", return_value=None),
            patch("gms_mcp.install_support.common._installed_console_script", return_value=None),
            redirect_stdout(buffer),
        ):
            ret = main(argv)
        return ret, buffer.getvalue()

    def test_check_json_actions_emit_json_when_gms_mcp_is_not_installed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            with temporary_home(Path(tmpdir) / "home"):
                for flags in (
                    ["--codex-check-json"],
                    ["--antigravity-check-json"],
                    ["--client", "codex", "--action", "check-json"],
                ):
                    with self.subTest(flags=flags):
                        base = ["--workspace-root", str(workspace), "--non-interactive", "--dry-run"]
                        _ret, output = self._run([*base, *flags])
                        self.assertNotIn("[ERROR]", output)
                        self.assertIsInstance(json.loads(output), dict)

    def test_setup_still_refuses_when_gms_mcp_is_not_installed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").touch()
            with temporary_home(Path(tmpdir) / "home"):
                argv = ["--workspace-root", str(workspace), "--non-interactive", "--dry-run", "--codex"]
                ret, output = self._run(argv)
            self.assertEqual(ret, 2)
            self.assertIn("gms-mcp was not found on a trusted PATH", output)


class TestCredentialRedaction(unittest.TestCase):
    def test_mixed_case_credentials_hidden_in_checks_and_previews(self):
        with tempfile.TemporaryDirectory() as directory, temporary_home(Path(directory)):
            root = Path(directory).resolve()
            config = root / ".codex" / "config.toml"
            config.parent.mkdir()
            names = ["apiKey", "authToken", "clientSecret", "APIKey", "api-key", "API_TOKEN", "apikey"]
            config.write_text(
                '[mcp_servers.other]\nargs = ["--apiKey=marker-key", "--authToken", "marker-token"]\n'
                "[mcp_servers.other.env]\n" + "".join(f'{key}="marker-{key}"\n' for key in names)
            )
            for flags in (
                ["--codex-check"],
                ["--codex-check-json"],
                ["--client", "codex", "--action", "check-json"],
                ["--client", "codex", "--dry-run"],
            ):
                with self.subTest(flags=flags), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(
                        main(["--workspace-root", str(root), "--server-name", "other", "--non-interactive", *flags]), 0
                    )
                    self.assertNotIn("marker-", output.getvalue())
                    self.assertIn("***REDACTED***", output.getvalue())


if __name__ == "__main__":
    unittest.main()
