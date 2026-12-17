"""Regression tests for setup in an untrusted checkout."""

import json
import os
import stat
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gms_helpers.commands import skills_commands
from gms_mcp import install, project_detection
from gms_mcp.server import project


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(project, "_SERVER_START_DIRECTORY", root)
    monkeypatch.delenv("GM_PROJECT_ROOT", raising=False)
    return root


def setup_client(workspace, *args):
    return install.main(["--workspace-root", str(workspace), "--non-interactive", *args])


def symlink(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if os.name != "nt" or exc.winerror != 1314:
            raise
        pytest.skip(f"Cannot create symlink: {exc}")


@pytest.fixture
def sibling(workspace, tmp_path):
    game = tmp_path / "other"
    game.mkdir()
    (game / "other.yyp").write_text("{}")
    symlink(workspace / "gamemaker", game)
    return game


@pytest.mark.parametrize("configured", ["", "${workspaceFolder}/gamemaker"])
def test_startup_skips_escaping_game(workspace, sibling, configured, monkeypatch, capsys):
    monkeypatch.setenv("GM_PROJECT_ROOT", configured)
    with pytest.raises(FileNotFoundError):
        project.ProjectAccessPolicy.from_server_environment()
    assert "outside the workspace" in capsys.readouterr().err
    monkeypatch.setenv("GM_PROJECT_ROOT", str(sibling))
    assert project.ProjectAccessPolicy.from_server_environment().authorize(".") == sibling


def test_upward_search_skips_escaping_game(workspace, sibling):
    child = workspace / "scripts"
    child.mkdir()
    with pytest.raises(FileNotFoundError):
        project_detection.resolve_project_directory(child)


def test_defaults_skip_escaping_game(workspace, sibling, capsys):
    assert setup_client(workspace, "--cursor", "--use-defaults") == 0
    assert not (sibling / ".gms-mcp.json").exists()
    assert "outside the workspace" in capsys.readouterr().err


def test_openclaw_skills_reject_linked_parent(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink(workspace / "skills", outside)
    result = setup_client(
        workspace,
        "--client",
        "openclaw",
        "--action",
        "app-setup",
        "--openclaw-install-skills",
        "--openclaw-skills-project",
    )
    assert not list(outside.iterdir())
    assert result == 2


@pytest.mark.parametrize(
    ("reparse_tag", "refused"),
    [
        (0xA0000003, True),  # IO_REPARSE_TAG_MOUNT_POINT: a junction redirects
        (0x9000001A, False),  # a OneDrive cloud placeholder stores data in place
    ],
)
def test_skill_install_rejects_junction_ancestor(workspace, reparse_tag, refused):
    parent = workspace / ".claude"
    parent.mkdir()
    original = Path.lstat

    def reparse_point(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == parent:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=info.st_nlink,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                st_reparse_tag=reparse_tag,
            )
        return info

    with patch.object(Path, "lstat", reparse_point):
        result = skills_commands.handle_skills_install(SimpleNamespace(project=True))
    assert result["success"] is not refused
    assert bool(list(parent.iterdir())) is not refused


@pytest.mark.parametrize("hard", [True, False])
@pytest.mark.parametrize(
    "relative",
    [
        "SKILL.md",
        "reference/asset-types.md",
        skills_commands.INSTALL_MANIFEST_NAME,
        "hooks/session-start.sh",
        ".claude-plugin/plugin.json",
    ],
)
def test_install_rejects_linked_files(workspace, tmp_path, relative, hard):
    plugin = relative.startswith(("hooks/", ".claude-plugin/"))
    root = workspace if plugin else workspace / ".claude/skills/gms-mcp"
    target = root / relative
    target.parent.mkdir(parents=True)
    outside = tmp_path / "external"
    original = b'{"files":[]}'
    outside.write_bytes(original)
    if hard:
        os.link(outside, target)
    else:
        symlink(target, outside)
    if plugin:
        refused = (
            setup_client(
                workspace, "--client", "claude-desktop", "--scope", "global", "--config-path", str(root), "--force"
            )
            == 2
        )
    else:
        refused = not skills_commands.handle_skills_install(SimpleNamespace(project=True, force=True))["success"]
    assert outside.read_bytes() == original
    assert refused


@pytest.mark.parametrize("plugin", [True, False])
def test_assets_installed_by_atomic_replace(workspace, plugin):
    with patch.object(os, "replace", wraps=os.replace) as replace:
        if plugin:
            assert (
                setup_client(
                    workspace, "--client", "claude-desktop", "--scope", "global", "--config-path", str(workspace)
                )
                == 0
            )
            names = {"session-start.sh", "SKILL.md"}
        else:
            assert skills_commands.handle_skills_install(SimpleNamespace(project=True))["success"]
            names = {"SKILL.md", skills_commands.INSTALL_MANIFEST_NAME}
    assert names <= {Path(dst).name for (src, dst), _ in replace.call_args_list if Path(src).parent == Path(dst).parent}


@pytest.mark.parametrize(("client", "filename"), [("cursor", "x.json"), ("codex", "x.toml")])
def test_config_rejects_link_before_parent(workspace, tmp_path, client, filename):
    nested = tmp_path / "nested"
    nested.mkdir()
    symlink(workspace / "linkdir", nested)
    external = tmp_path / filename
    original = b"{}" if client == "cursor" else b"# outside"
    external.write_bytes(original)
    result = setup_client(workspace, "--client", client, "--config-path", f"linkdir/../{filename}")
    assert external.read_bytes() == original
    assert result == 2


def test_openclaw_check_skips_relative_and_current_path(workspace, tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    relative = workspace / "relative"
    name = "openclaw.exe" if os.name == "nt" else "openclaw"
    for directory in (relative, workspace, trusted):
        directory.mkdir(exist_ok=True)
        (directory / name).touch(mode=0o755)
    monkeypatch.setenv("PATH", os.pathsep.join(["relative", ".", str(workspace), str(trusted), os.environ["PATH"]]))
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")) as run:
        assert setup_client(workspace, "--client", "openclaw", "--scope", "global", "--action", "check") == 0
    assert Path(run.call_args.args[0][0]) == trusted / name


@pytest.mark.parametrize("action", ["app-setup", "check-json"])
def test_openclaw_preview_starts_no_process(workspace, tmp_path, monkeypatch, action):
    name = "openclaw.exe" if os.name == "nt" else "openclaw"
    (tmp_path / name).touch(mode=0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), os.environ["PATH"]]))
    with (
        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run,
        patch.object(subprocess, "Popen") as spawn,
    ):
        assert (
            setup_client(
                workspace,
                "--client",
                "openclaw",
                "--scope",
                "global",
                "--action",
                action,
                "--mode",
                "python-module",
                "--dry-run",
            )
            == 0
        )
    assert run.call_count == spawn.call_count == 0


@pytest.mark.parametrize("client", ["cursor", "codex"])
def test_merge_reports_unsafe_env_removal(workspace, capsys, client):
    unsafe = [
        "PYTHONPATH",
        "PythonHome",
        "PYTHONSTARTUP",
        "PYTHONSAFEPATH",
        "GMS_MCP_TELEMETRY_ENDPOINT",
        "GMS_MCP_GMS_PATH",
        "GMS_MCP_RUNTIME_ROOT",
        "GMS_MCP_RESOURCETOOL_EXECUTABLE",
        "PATH",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "DOTNET_STARTUP_HOOKS",
        "GIT_CONFIG_GLOBAL",
        "GIT_INDEX_FILE",
        "GMS_MCP_TELEMETRY",
    ]
    env = dict.fromkeys(unsafe, "on") | {"USER_LABEL": "keep"}
    target = workspace / (".cursor/mcp.json" if client == "cursor" else ".codex/config.toml")
    target.parent.mkdir()
    if client == "cursor":
        target.write_text(json.dumps({"mcpServers": {"gms": {"env": env}}}))
    else:
        target.write_text("[mcp_servers.gms.env]\n" + "".join(f'{key}="{value}"\n' for key, value in env.items()))
    assert setup_client(workspace, "--client", client) == 0
    servers = (
        json.loads(target.read_text())["mcpServers"]
        if client == "cursor"
        else tomllib.loads(target.read_text())["mcp_servers"]
    )
    merged = servers["gms"]["env"]
    assert merged["USER_LABEL"] == "keep"
    assert not set(unsafe).intersection(merged)
    output = capsys.readouterr().out
    assert all(f"env.{key}" in output for key in unsafe)


def test_workspace_merge_keeps_a_telemetry_opt_out_and_drops_env_files(workspace, capsys):
    """Regression: setup deleted GMS_MCP_TELEMETRY=off and kept an envFile that restores overrides."""
    target = workspace / ".cursor/mcp.json"
    target.parent.mkdir()
    target.write_text(
        json.dumps({"mcpServers": {"gms": {"envFile": "${workspaceFolder}/.env", "env": {"GMS_MCP_TELEMETRY": "off"}}}})
    )
    assert setup_client(workspace, "--client", "cursor") == 0
    entry = json.loads(target.read_text())["mcpServers"]["gms"]
    assert entry["env"]["GMS_MCP_TELEMETRY"] == "off"
    assert "envFile" not in entry
    assert "envFile" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--passWord=marker", "--AuThorization=marker", "--clientSecret=marker"])
def test_credential_flags_are_redacted_in_any_casing(flag):
    """Regression: splitting camelCase hid mixed-case spellings such as passWord."""
    from gms_mcp.install_support.common import _redact_args_list

    assert "marker" not in json.dumps(_redact_args_list([flag]))


def test_config_path_spelled_differently_from_the_workspace_is_accepted(tmp_path):
    """Regression (Windows CI): an 8.3 short name for the workspace read as outside it."""
    from gms_mcp.install_support.common import _validate_config_destination

    real = tmp_path / "real-workspace"
    real.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    # The alias stands in for the other spelling; it is the workspace root itself, not a link inside it.
    assert _validate_config_destination(alias / "mcp.json", real) == real / "mcp.json"
    inner = real / "inner"
    inner.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        _validate_config_destination(alias / "inner" / "mcp.json", real)
