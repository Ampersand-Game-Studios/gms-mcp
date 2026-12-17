#!/usr/bin/env python3
"""Coverage tests for bridge_server and gms_mcp.install."""

from __future__ import annotations

import io
import builtins
import json
import os
import queue
import socket
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers.bridge_server import BridgeServer
from gms_mcp import install as install_module
from gms_mcp.install_support import client_configs, common, flow, naming, project as project_setup


def _capture_output(func, *args, **kwargs):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        result = func(*args, **kwargs)
    return result, buffer.getvalue()


@contextmanager
def temporary_home(home_dir: Path):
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
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TestBridgeServerCoverage(unittest.TestCase):
    def test_start_and_cleanup_failure_paths(self):
        server = BridgeServer(port=6540)
        fake_socket = MagicMock()
        fake_socket.bind.side_effect = OSError("bind fail")
        with patch("socket.socket", return_value=fake_socket):
            with self.assertLogs("gms_helpers.bridge_server", level="ERROR") as logs:
                result = server.start()
        self.assertFalse(result)
        self.assertTrue(any("bind fail" in message for message in logs.output))

        server._server_socket = MagicMock()
        server._server_socket.close.side_effect = OSError("close fail")
        server._cleanup_server()
        self.assertIsNone(server._server_socket)

    def test_disconnect_receive_send_and_process_message_branches(self):
        server = BridgeServer(port=6541)
        server._connected = True
        callback_called = []
        server._on_disconnect = lambda: callback_called.append("disconnect")
        pending = SimpleNamespace(completed_at=None, error=None)
        server._pending_commands = {"cmd_1": pending}
        server._client_socket = MagicMock()
        server._client_socket.close.side_effect = OSError("close fail")
        server._disconnect_client()
        self.assertEqual(pending.error, "Game disconnected")
        self.assertEqual(callback_called, ["disconnect"])

        server._running = True
        server._connected = True
        recv_socket = MagicMock()
        recv_socket.recv.side_effect = [socket.timeout(), b""]
        server._client_socket = recv_socket
        _capture_output(server._receive_loop, recv_socket)
        self.assertFalse(server.is_connected)

        server._running = True
        server._connected = True
        send_socket = MagicMock()
        server._client_socket = send_socket
        commands = MagicMock()

        def empty_then_disconnect(*args, **kwargs):
            server._connected = False
            server._client_socket = None
            raise queue.Empty()

        commands.get.side_effect = empty_then_disconnect
        server._send_loop(send_socket, commands)

        server._running = True
        server._connected = True
        server._command_queue = queue.Queue()
        server._command_queue.put(("cmd_2", "ping"))
        server._pending_commands = {"cmd_2": SimpleNamespace(error=None, completed_at=None)}
        server._client_socket = MagicMock()
        server._client_socket.sendall.side_effect = OSError("send fail")
        server._send_loop(server._client_socket, server._command_queue)
        self.assertFalse(server.is_connected)
        self.assertEqual(server._pending_commands["cmd_2"].error, "Game disconnected")

        server.MAX_LOG_BUFFER = 1
        server._on_log = lambda _entry: (_ for _ in ()).throw(RuntimeError("log callback fail"))
        server._process_message("LOG:hello world")
        self.assertEqual(len(server._log_buffer), 1)
        server._process_message("RSP:cmd_3")
        self.assertEqual(server.get_logs(count=10)[0]["message"], "hello world")

    def test_command_timeout_disconnect_and_async_branches(self):
        server = BridgeServer(port=6542)
        server._connected = True
        with (
            patch("time.sleep", side_effect=lambda _seconds: None),
            patch(
                "time.time",
                side_effect=[0.0, 0.0, 10.0, 10.0],
            ),
        ):
            result = server.send_command("ping", timeout=0.1)
        self.assertFalse(result.success)
        self.assertEqual(result.error, "Command timed out")

        server = BridgeServer(port=6543)
        server._connected = True
        time_values = iter([0.0, 0.0, 0.01, 0.02, 0.03])

        def disconnecting_sleep(_seconds):
            server._connected = False

        with (
            patch("time.sleep", side_effect=disconnecting_sleep),
            patch(
                "time.time",
                side_effect=lambda: next(time_values),
            ),
        ):
            result = server.send_command("ping", timeout=0.5)
        self.assertFalse(result.success)
        self.assertEqual(result.error, "Game disconnected")

        server = BridgeServer(port=6544)
        server._connected = True
        cmd_id = server.send_command_async("ping")
        self.assertGreaterEqual(len(cmd_id), 32)
        self.assertFalse(cmd_id.startswith("cmd_"))
        self.assertIsNotNone(server.get_command_result(cmd_id))

        server._running = True
        server._server_socket = None
        server._server_loop()


class TestInstallCoverage(unittest.TestCase):
    def test_project_root_selection_and_common_helpers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "game.yyp").touch()
            nested = workspace / "nested"
            nested.mkdir()
            selected, candidates = common._select_gm_project_root(
                workspace_root=workspace,
                requested_root="nested/..",
                non_interactive=True,
            )
            self.assertEqual(selected.resolve(), workspace.resolve())
            self.assertEqual(candidates, [])

        entry = common._resolve_json_entry_root(
            {"mcpServers": {"gms": {"command": "cmd"}}, "plain": {}},
            server_name="gms",
        )
        self.assertEqual(entry["command"], "cmd")
        self.assertIsNone(common._resolve_json_entry_root({"gms": {"command": "cmd"}}, server_name="gms"))

        env = {}
        common._apply_safe_profile_env(env, enabled=True)
        self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "600")
        self.assertEqual(env["GMS_MCP_ENABLE_DIRECT"], "0")
        self.assertEqual(env["GMS_MCP_REQUIRE_DRY_RUN"], "1")

        env = {"GMS_MCP_DEFAULT_TIMEOUT_SECONDS": "9999"}
        common._apply_safe_profile_env(env, enabled=True)
        self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "600")

        env = {"GMS_MCP_DEFAULT_TIMEOUT_SECONDS": "bad"}
        common._apply_safe_profile_env(env, enabled=True)
        self.assertEqual(env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"], "600")

        result = common._validate_common_entry({"command": "", "args": "bad", "env": {}}, require_project_root=True)
        self.assertFalse(result.ready)
        self.assertGreater(len(result.problems), 1)

        state = common._collect_standard_check_state(
            client="cursor",
            scope="workspace",
            config_path=Path("/tmp/missing.json"),
            server_name="gms",
            not_applicable_reason="not applicable",
        )
        self.assertTrue(state.readiness.not_applicable)

        print_result, output = _capture_output(common._print_standard_check, state)
        self.assertEqual(print_result, 0)
        self.assertIn("not found", output)
        _print_json, json_output = _capture_output(common._print_standard_check_json, state)
        self.assertIn('"not_applicable": true', json_output.lower())
        _summary, summary_output = _capture_output(common._print_standard_app_setup_summary, state)
        self.assertIn("readiness summary", summary_output)

        with self.assertRaises(ValueError):
            common._resolve_launcher(mode="unknown", python_command="python")

    def test_antigravity_and_codex_helper_branches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            output_path = root / "config.json"
            output_path.write_text(json.dumps({"mcpServers": {"old": {"command": "old"}}}), encoding="utf-8")
            _, _, merged, _ = client_configs._generate_antigravity_config(
                workspace_root=workspace,
                output_path=output_path,
                server_name="gms",
                command="cmd",
                args_prefix=[],
                gm_project_root=workspace,
                safe_profile=False,
                dry_run=True,
            )
            self.assertIn("gms", merged["mcpServers"])
            self.assertIn("old", merged["mcpServers"])

            backup = common._write_json_atomic_with_backup(output_path=output_path, payload={"mcpServers": {}})
            self.assertIsNotNone(backup)
            self.assertTrue(backup.exists())

            malformed = root / "bad.json"
            malformed.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                common._parse_json_object_or_raise(text="[]", source_label=str(malformed))

            with self.assertRaises(ValueError):
                client_configs._validate_antigravity_sections(
                    parsed={"mcpServers": []}, source_label="bad", server_name="gms"
                )

            with self.assertRaises(ValueError):
                client_configs._validate_codex_sections(
                    parsed={"mcp_servers": []}, source_label="bad", server_name="gms"
                )

            output_toml = workspace / ".codex" / "config.toml"
            output_toml.parent.mkdir(parents=True)
            output_toml.write_text("[mcp_servers]\ngms = []\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                client_configs._generate_codex_config(
                    workspace_root=workspace,
                    output_path=output_toml,
                    server_name="gms",
                    command="cmd",
                    args_prefix=[],
                    gm_project_root=workspace,
                    dry_run=True,
                )

    def test_setup_project_config_and_openclaw_skill_branches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir)
            config_path = project_root / naming.PROJECT_CONFIG_FILE

            result, output = _capture_output(
                project_setup._setup_project_config,
                gm_project_root=project_root,
                non_interactive=True,
                skip_config=False,
                use_defaults=False,
                dry_run=False,
            )
            self.assertIsNone(result)
            self.assertIn("Skipping config file creation", output)

            result, output = _capture_output(
                project_setup._setup_project_config,
                gm_project_root=project_root,
                non_interactive=True,
                skip_config=False,
                use_defaults=True,
                dry_run=True,
            )
            self.assertEqual(result, config_path)
            self.assertIn("Would create", output)

            config_path.write_text("{}", encoding="utf-8")
            result, output = _capture_output(
                project_setup._setup_project_config,
                gm_project_root=project_root,
                non_interactive=True,
                skip_config=False,
                use_defaults=True,
                dry_run=False,
            )
            self.assertEqual(result, config_path)
            self.assertIn("already exists", output)

        with patch("gms_mcp.install_support.flow.resolve_client_spec") as resolve_spec:
            resolve_spec.return_value = SimpleNamespace(key="client", workspace_supported=False, global_supported=True)
            self.assertIn(
                "does not support workspace",
                flow._scope_not_applicable_reason(client="client", scope="workspace"),
            )

        real_import = builtins.__import__

        def _failing_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "gms_helpers.commands.skills_commands":
                raise ImportError("missing skills module")
            return real_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=_failing_import):
            result, output = _capture_output(
                flow._maybe_install_openclaw_skills,
                enable=True,
                project_scope=True,
                workspace_root=PROJECT_ROOT,
            )
        self.assertEqual(result, 0)
        self.assertIn("Could not load OpenClaw skills installer", output)

        fake_module = SimpleNamespace(handle_skills_install=lambda _args: {"success": False})
        with patch.dict(sys.modules, {"gms_helpers.commands.skills_commands": fake_module}):
            result, output = _capture_output(
                flow._maybe_install_openclaw_skills,
                enable=True,
                project_scope=True,
                workspace_root=PROJECT_ROOT,
            )
        self.assertEqual(result, 2)
        self.assertIn("skills install failed", output)

    def test_run_canonical_and_main_branches(self):
        with (
            patch("gms_mcp.install_support.flow.CLIENT_ACTIONS", ["setup"]),
            patch("gms_mcp.install_support.flow.CLIENT_SCOPES", ["workspace"]),
        ):
            result, output = _capture_output(
                flow._run_canonical_flow,
                client="cursor",
                scope="workspace",
                action="bad",
                workspace_root=PROJECT_ROOT,
                gm_project_root=None,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=True,
                safe_profile=False,
                config_path_override=None,
                openclaw_install_skills=False,
                openclaw_skills_project=False,
            )
        self.assertEqual(result, 2)
        self.assertIn("Unsupported action", output)

        with (
            patch("gms_mcp.install_support.flow.CLIENT_ACTIONS", ["setup", "check"]),
            patch("gms_mcp.install_support.flow.CLIENT_SCOPES", ["workspace"]),
        ):
            result, output = _capture_output(
                flow._run_canonical_flow,
                client="cursor",
                scope="global",
                action="setup",
                workspace_root=PROJECT_ROOT,
                gm_project_root=None,
                server_name="gms",
                command="gms-mcp",
                args_prefix=[],
                dry_run=True,
                safe_profile=False,
                config_path_override=None,
                openclaw_install_skills=False,
                openclaw_skills_project=False,
            )
        self.assertEqual(result, 2)
        self.assertIn("Unsupported scope", output)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            workspace.mkdir()
            (workspace / "game.yyp").touch()
            home_dir = Path(temp_dir) / "home"
            with temporary_home(home_dir):
                codex_cfg = workspace / ".codex" / "config.toml"
                codex_cfg.parent.mkdir(parents=True)
                codex_cfg.write_text(
                    '[mcp_servers.gms]\ncommand = "gms-mcp"\nargs = []\n\n'
                    '[mcp_servers.gms.env]\nGM_PROJECT_ROOT = "."\nPYTHONUNBUFFERED = "1"\n',
                    encoding="utf-8",
                )
                ag_cfg = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
                ag_cfg.parent.mkdir(parents=True)
                ag_cfg.write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "gms": {
                                    "command": "gms-mcp",
                                    "args": [],
                                    "env": {"GM_PROJECT_ROOT": str(workspace), "PYTHONUNBUFFERED": "1"},
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                result, output = _capture_output(
                    install_module.main,
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--codex-check",
                        "--antigravity-check",
                    ],
                )
            self.assertEqual(result, 0)
            self.assertIn("[INFO] Codex workspace config:", output)
            self.assertIn("[INFO] Ready for Antigravity: yes", output)

    def test_interactive_project_selection_and_config_setup_branches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            candidates = [workspace / "game_a", workspace / "game_b"]
            for candidate in candidates:
                candidate.mkdir()

            fake_stdin = SimpleNamespace(isatty=lambda: True)
            with (
                patch("gms_mcp.install_support.common._detect_gm_project_roots", return_value=candidates),
                patch("gms_mcp.install_support.common.sys.stdin", fake_stdin),
                patch("builtins.input", side_effect=["bad", "9", "2"]),
            ):
                selected, output = _capture_output(
                    common._select_gm_project_root,
                    workspace_root=workspace,
                    requested_root=None,
                    non_interactive=False,
                )
            self.assertEqual(selected[0], candidates[1])
            self.assertEqual(selected[1], candidates)
            self.assertIn("Enter a number", output)
            self.assertIn("Out of range", output)

            with (
                patch("gms_mcp.install_support.common._detect_gm_project_roots", return_value=candidates),
                patch("gms_mcp.install_support.common.sys.stdin", fake_stdin),
                patch("builtins.input", return_value=""),
            ):
                selected, _output = _capture_output(
                    common._select_gm_project_root,
                    workspace_root=workspace,
                    requested_root=None,
                    non_interactive=False,
                )
            self.assertIsNone(selected[0])

            with (
                patch("gms_mcp.install_support.project.sys.stdin", fake_stdin),
                patch("builtins.input", side_effect=["maybe", "n"]),
            ):
                result, output = _capture_output(
                    project_setup._setup_project_config,
                    gm_project_root=workspace,
                    non_interactive=False,
                    skip_config=False,
                    use_defaults=False,
                    dry_run=False,
                )
            self.assertIsNone(result)
            self.assertIn("Please enter Y or N", output)
            self.assertIn("Skipping config file creation.", output)

            config_path = workspace / naming.PROJECT_CONFIG_FILE
            with (
                patch("gms_mcp.install_support.project.sys.stdin", fake_stdin),
                patch("builtins.input", return_value="y"),
                patch(
                    "gms_mcp.install_support.project.create_default_config_file",
                    return_value=config_path,
                ),
            ):
                result, output = _capture_output(
                    project_setup._setup_project_config,
                    gm_project_root=workspace,
                    non_interactive=False,
                    skip_config=False,
                    use_defaults=False,
                    dry_run=False,
                )
            self.assertEqual(result, config_path)
            self.assertIn("Created project config", output)

            with (
                patch("gms_mcp.install_support.project.sys.stdin", fake_stdin),
                patch("builtins.input", return_value="y"),
                patch(
                    "gms_mcp.install_support.project.create_default_config_file",
                    side_effect=FileExistsError("exists"),
                ),
            ):
                result, output = _capture_output(
                    project_setup._setup_project_config,
                    gm_project_root=workspace,
                    non_interactive=False,
                    skip_config=False,
                    use_defaults=False,
                    dry_run=False,
                )
            self.assertEqual(result, config_path)
            self.assertIn("already exists", output)

            with (
                patch("gms_mcp.install_support.project.sys.stdin", fake_stdin),
                patch("builtins.input", return_value="y"),
                patch(
                    "gms_mcp.install_support.project.create_default_config_file",
                    side_effect=RuntimeError("boom"),
                ),
            ):
                result, output = _capture_output(
                    project_setup._setup_project_config,
                    gm_project_root=workspace,
                    non_interactive=False,
                    skip_config=False,
                    use_defaults=False,
                    dry_run=False,
                )
            self.assertIsNone(result)
            self.assertIn("Could not create config file: boom", output)

    def test_collect_client_check_state_special_cases(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            bare_config = workspace / "bare.json"
            bare_config.write_text(
                json.dumps(
                    {
                        "gms": {
                            "command": "gms-mcp",
                            "args": [],
                            "env": {"GM_PROJECT_ROOT": "/tmp/project", "PYTHONUNBUFFERED": "1"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            state = flow._collect_client_check_state(
                client="claude-code",
                scope="workspace",
                workspace_root=workspace,
                server_name="gms",
                config_path_override=str(bare_config),
            )
            self.assertFalse(state.readiness.ready)
            self.assertIsNone(state.entry)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            workspace.mkdir()
            home_dir = Path(temp_dir) / "home"
            with temporary_home(home_dir):
                plugin_dir = home_dir / ".claude" / "plugins" / "gms-mcp"
                plugin_dir.mkdir(parents=True)
                (plugin_dir / ".mcp.json").write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "gms": {
                                    "command": "gms-mcp",
                                    "args": [],
                                    "env": {
                                        "GM_PROJECT_ROOT": "/tmp/project",
                                        "PYTHONUNBUFFERED": "1",
                                    },
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                state = flow._collect_client_check_state(
                    client="claude-desktop",
                    scope="global",
                    workspace_root=workspace,
                    server_name="gms",
                    config_path_override=None,
                )
            self.assertFalse(state.readiness.ready)
            self.assertTrue(any("manifest" in problem for problem in state.readiness.problems))
            self.assertTrue(any("hooks" in problem for problem in state.readiness.problems))
            self.assertTrue(any("skills" in problem for problem in state.readiness.problems))

        fake_spec = SimpleNamespace(
            key="fake",
            workspace_supported=False,
            global_supported=False,
            workspace_relpath="configs/workspace.json",
            global_relpath=".fake/config.json",
            global_path=lambda: Path.home() / ".fake/config.json",
            resolve_path=lambda **_kwargs: Path("/tmp/unused"),
        )
        with (
            patch("gms_mcp.install_support.flow.resolve_client_spec", return_value=fake_spec),
            patch(
                "gms_mcp.install_support.flow._scope_not_applicable_reason",
                return_value="not applicable",
            ),
        ):
            state = flow._collect_client_check_state(
                client="fake",
                scope="workspace",
                workspace_root=Path("/tmp/workspace"),
                server_name="gms",
                config_path_override="custom/config.json",
            )
        self.assertTrue(state.readiness.not_applicable)
        self.assertTrue(state.path.replace("\\", "/").endswith("custom/config.json"))

        with (
            patch("gms_mcp.install_support.flow.resolve_client_spec", return_value=fake_spec),
            patch(
                "gms_mcp.install_support.flow._scope_not_applicable_reason",
                return_value="not applicable",
            ),
        ):
            state = flow._collect_client_check_state(
                client="fake",
                scope="workspace",
                workspace_root=Path("/tmp/workspace"),
                server_name="gms",
                config_path_override=None,
            )
        self.assertTrue(state.path.replace("\\", "/").endswith("configs/workspace.json"))

        with (
            patch("gms_mcp.install_support.flow.resolve_client_spec", return_value=fake_spec),
            patch(
                "gms_mcp.install_support.flow._scope_not_applicable_reason",
                return_value="not applicable",
            ),
        ):
            with temporary_home(Path(tempfile.mkdtemp())):
                state = flow._collect_client_check_state(
                    client="fake",
                    scope="global",
                    workspace_root=Path("/tmp/workspace"),
                    server_name="gms",
                    config_path_override=None,
                )
        self.assertIn(".fake/config.json", state.path.replace("\\", "/"))

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            bad_toml = workspace / ".codex" / "config.toml"
            bad_toml.parent.mkdir(parents=True)
            bad_toml.write_text("[mcp_servers.gms\nbroken", encoding="utf-8")
            state = flow._collect_client_check_state(
                client="codex",
                scope="workspace",
                workspace_root=workspace,
                server_name="gms",
                config_path_override=None,
            )
        self.assertFalse(state.readiness.ready)
        self.assertTrue(state.readiness.problems)

    def test_run_setup_for_client_branch_matrix(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            gm_project_root = workspace / "gamemaker"
            gm_project_root.mkdir(parents=True)
            (gm_project_root / "game.yyp").write_text("{}", encoding="utf-8")
            home_dir = root / "home"
            home_dir.mkdir()

            cases = [
                ("cursor", "workspace", workspace / ".cursor" / "mcp.json", "Cursor config"),
                ("codex", "workspace", workspace / ".codex" / "config.toml", "Codex config"),
                (
                    "antigravity",
                    "global",
                    home_dir / ".gemini" / "antigravity" / "mcp_config.json",
                    "Antigravity config",
                ),
                (
                    "antigravity",
                    "workspace",
                    workspace / "mcp-configs" / "antigravity.mcp.json",
                    "Antigravity workspace config",
                ),
                ("claude-code", "workspace", workspace / ".mcp.json", "Claude Code config"),
                (
                    "claude-desktop",
                    "global",
                    home_dir / ".claude" / "plugins" / "gms-mcp" / ".mcp.json",
                    "Claude Desktop plugin",
                ),
                ("vscode", "workspace", workspace / "mcp-configs" / "vscode.mcp.json", "vscode config"),
            ]

            with temporary_home(home_dir):
                for client, scope, expected_file, label in cases:
                    with self.subTest(client=client, scope=scope):
                        dry_code, dry_output = _capture_output(
                            flow._run_setup_for_client,
                            client=client,
                            scope=scope,
                            workspace_root=workspace,
                            gm_project_root=gm_project_root,
                            server_name="gms",
                            command="gms-mcp",
                            args_prefix=[],
                            dry_run=True,
                            safe_profile=False,
                            config_path_override=None,
                        )
                        self.assertEqual(dry_code, 0)
                        self.assertIn(label, dry_output)
                        self.assertFalse(expected_file.exists())

                        write_code, _write_output = _capture_output(
                            flow._run_setup_for_client,
                            client=client,
                            scope=scope,
                            workspace_root=workspace,
                            gm_project_root=gm_project_root,
                            server_name="gms",
                            command="gms-mcp",
                            args_prefix=[],
                            dry_run=False,
                            safe_profile=False,
                            config_path_override=None,
                        )
                        self.assertEqual(write_code, 0)
                        self.assertTrue(expected_file.is_file())
                        if expected_file.suffix == ".json":
                            parsed = json.loads(expected_file.read_text(encoding="utf-8"))
                            servers = parsed.get("servers") if client == "vscode" else parsed.get("mcpServers")
                            self.assertIsInstance(servers, dict)
                            self.assertIn("gms", servers)
                            self.assertEqual(servers["gms"]["command"], "gms-mcp")
                        else:
                            self.assertIn("[mcp_servers.gms]", expected_file.read_text(encoding="utf-8"))

                # Malformed existing files fail cleanly with exit code 2.
                (workspace / ".codex" / "config.toml").write_text("[mcp_servers.gms\nbroken", encoding="utf-8")
                bad_codex, bad_codex_out = _capture_output(
                    flow._run_setup_for_client,
                    client="codex",
                    scope="workspace",
                    workspace_root=workspace,
                    gm_project_root=gm_project_root,
                    server_name="gms",
                    command="gms-mcp",
                    args_prefix=[],
                    dry_run=True,
                    safe_profile=False,
                    config_path_override=None,
                )
                self.assertEqual(bad_codex, 2)
                self.assertIn("Could not generate Codex config", bad_codex_out)

                (home_dir / ".gemini" / "antigravity" / "mcp_config.json").write_text("{broken", encoding="utf-8")
                bad_ag, bad_ag_out = _capture_output(
                    flow._run_setup_for_client,
                    client="antigravity",
                    scope="global",
                    workspace_root=workspace,
                    gm_project_root=gm_project_root,
                    server_name="gms",
                    command="gms-mcp",
                    args_prefix=[],
                    dry_run=True,
                    safe_profile=False,
                    config_path_override=None,
                )
                self.assertEqual(bad_ag, 2)
                self.assertIn("Could not generate Antigravity config", bad_ag_out)

    def test_canonical_flow_and_main_branch_matrix(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "project.yyp").write_text("{}", encoding="utf-8")
            home_dir = root / "home"
            home_dir.mkdir()

            with temporary_home(home_dir):
                # Canonical app-setup -> check -> check-json on real files.
                for client, scope, expected_file in (
                    ("cursor", "workspace", workspace / ".cursor" / "mcp.json"),
                    ("codex", "workspace", workspace / ".codex" / "config.toml"),
                    ("openclaw", "workspace", workspace / "mcp-configs" / "openclaw.mcp.json"),
                ):
                    with self.subTest(client=client, scope=scope):
                        app_code, _ = _capture_output(
                            flow._run_canonical_flow,
                            client=client,
                            scope=scope,
                            action="app-setup",
                            workspace_root=workspace,
                            gm_project_root=workspace,
                            server_name="gms",
                            command="gms-mcp",
                            args_prefix=[],
                            dry_run=False,
                            safe_profile=False,
                            config_path_override=None,
                            openclaw_install_skills=False,
                            openclaw_skills_project=False,
                        )
                        self.assertEqual(app_code, 0)
                        self.assertTrue(expected_file.is_file())

                        check_code, _ = _capture_output(
                            flow._run_canonical_flow,
                            client=client,
                            scope=scope,
                            action="check",
                            workspace_root=workspace,
                            gm_project_root=workspace,
                            server_name="gms",
                            command="gms-mcp",
                            args_prefix=[],
                            dry_run=False,
                            safe_profile=False,
                            config_path_override=None,
                            openclaw_install_skills=False,
                            openclaw_skills_project=False,
                        )
                        self.assertEqual(check_code, 0)

                        json_code, json_out = _capture_output(
                            flow._run_canonical_flow,
                            client=client,
                            scope=scope,
                            action="check-json",
                            workspace_root=workspace,
                            gm_project_root=workspace,
                            server_name="gms",
                            command="gms-mcp",
                            args_prefix=[],
                            dry_run=False,
                            safe_profile=False,
                            config_path_override=None,
                            openclaw_install_skills=False,
                            openclaw_skills_project=False,
                        )
                        self.assertEqual(json_code, 0)
                        self.assertTrue(json.loads(json_out)["ready"])

                # main(): antigravity global setup with missing --python warns and applies safe profile.
                ag_code, ag_out = _capture_output(
                    install_module.main,
                    [
                        "--workspace-root",
                        str(workspace),
                        "--non-interactive",
                        "--client",
                        "antigravity",
                        "--scope",
                        "global",
                        "--action",
                        "setup",
                        "--mode",
                        "python-module",
                        "--python",
                        "missing-python-executable-xyz",
                    ],
                )
                self.assertEqual(ag_code, 0)
                self.assertIn("not found; using", ag_out)
                ag_cfg = json.loads(
                    (home_dir / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8")
                )
                self.assertEqual(ag_cfg["mcpServers"]["gms"]["env"]["GMS_MCP_ENABLE_DIRECT"], "0")
                self.assertEqual(ag_cfg["mcpServers"]["gms"]["env"]["GMS_MCP_REQUIRE_DRY_RUN"], "1")

                # main(): --codex-check-json and --antigravity-check-json against real configs.
                codex_json_code, codex_json_out = _capture_output(
                    install_module.main,
                    ["--workspace-root", str(workspace), "--non-interactive", "--codex-check-json"],
                )
                self.assertEqual(codex_json_code, 0)
                self.assertTrue(json.loads(codex_json_out)["ready"])

                ag_json_code, ag_json_out = _capture_output(
                    install_module.main,
                    ["--workspace-root", str(workspace), "--non-interactive", "--antigravity-check-json"],
                )
                self.assertEqual(ag_json_code, 0)
                self.assertTrue(json.loads(ag_json_out)["ready"])

                # main(): --all --dry-run prints target paths without creating missing files.
                fresh_ws = root / "fresh-workspace"
                fresh_ws.mkdir()
                (fresh_ws / "project.yyp").write_text("{}", encoding="utf-8")
                all_code, all_out = _capture_output(
                    install_module.main,
                    ["--workspace-root", str(fresh_ws), "--non-interactive", "--all", "--dry-run"],
                )
                self.assertEqual(all_code, 0)
                self.assertIn("vscode.mcp.json", all_out)
                self.assertIn("openclaw.mcp.json", all_out)
                self.assertFalse((fresh_ws / "mcp-configs").exists())

                # main(): missing gms-mcp on PATH refuses setup.
                with (
                    patch("gms_mcp.install_support.common._which_without_cwd", return_value=None),
                    patch("gms_mcp.install_support.common._installed_console_script", return_value=None),
                ):
                    missing_code, missing_out = _capture_output(
                        install_module.main,
                        [
                            "--workspace-root",
                            str(fresh_ws),
                            "--non-interactive",
                            "--dry-run",
                            "--mode",
                            "command",
                        ],
                    )
                self.assertEqual(missing_code, 2)
                self.assertIn("gms-mcp was not found on a trusted PATH", missing_out)


if __name__ == "__main__":
    unittest.main()
