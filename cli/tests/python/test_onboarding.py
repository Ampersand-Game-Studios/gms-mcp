"""Guided setup, including failure cases where a project must stay untouched."""

import json
import sys
from types import SimpleNamespace

import pytest

from gms_mcp import cli, doctor_checks, onboarding
from gms_mcp.client_registry import resolve_client_spec


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(home))
    root = tmp_path / "games" / "Game One"
    root.mkdir(parents=True)
    (root / "game.yyp").write_text("{}")
    monkeypatch.chdir(root)
    monkeypatch.setattr(onboarding, "_installed_console_script", lambda _: sys.executable)
    return root


@pytest.mark.parametrize("client", onboarding.SETUP_INSTRUCTIONS)
def test_setup_and_diagnose(project, client, capsys):
    path = resolve_client_spec(client).resolve_path(workspace_root=project, scope="workspace", override=None)

    def check():
        return doctor_checks._build_client_checks(client=client, workspace_root=project, server_name="gms")[0]

    assert f"gms-mcp setup {client}" in check().recommendation[0]
    assert cli.main(["setup", client, "--dry-run"]) == 0
    assert not path.exists()
    assert not list((project.parent.parent / "home").iterdir())
    for mode, extra in [("read", []), ("edit", ["--edit"]), ("read", [])]:
        assert cli.main(["setup", client, *extra]) == 0
        text = capsys.readouterr().out
        assert "Connection pending" in text
        assert f'setup_code="{client}.{mode}.' in text
        assert ("gm_safe_delete" in text) == bool(extra)
        state = check()
        assert state.status == "ok", state.details
        env = state.metadata["active"]["entry"]["env"]
        assert env["GMS_MCP_READ_ONLY"] == ("0" if extra else "1")
        assert set(env["GMS_MCP_TOOLSETS"].split(",")) == ({"core", "assets"} if extra else {"core"})


def test_choose_client_and_discover_project(project, monkeypatch):
    monkeypatch.chdir(project.parent)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    assert cli.main(["setup"]) == 0
    assert (project / ".cursor/mcp.json").is_file()
    assert not (project.parent / ".cursor").exists()


def test_ambiguous_or_missing_project_refused(project, monkeypatch):
    monkeypatch.chdir(project.parent)
    other = project.parent / "game two"
    other.mkdir()
    monkeypatch.chdir(other)
    assert cli.main(["setup", "codex"]) == 2
    (other / "game.yyp").write_text("{}")
    monkeypatch.chdir(project.parent)
    assert cli.main(["setup", "codex"]) == 2
    assert not list(project.parent.rglob("config.toml"))


def test_bad_config_not_replaced(project):
    target = project / ".codex/config.toml"
    target.parent.mkdir()
    target.write_text("[oops")
    assert cli.main(["setup", "codex"]) != 0
    assert target.read_text() == "[oops"
    check = doctor_checks._build_client_checks(client="codex", workspace_root=project, server_name="gms")[0]
    assert check.status == "error"
    assert "TOML" in check.recommendation[0]


def test_cursor_diagnoses_old_directory_and_missing_launcher(project, capsys):
    from gms_mcp import doctor

    assert cli.main(["setup", "cursor"]) == 0
    path = project / ".cursor/mcp.json"
    config = json.loads(path.read_text())
    config["mcpServers"]["gms"].update(command=str(project / "missing"), cwd="${workspaceFolder}")
    path.write_text(json.dumps(config))
    capsys.readouterr()
    doctor.main(["--client", "cursor", "--project-root", str(project), "--json"])
    check = json.loads(capsys.readouterr().out)["checks"][-1]
    assert check["status"] == "warning"
    assert any("launcher" in detail for detail in check["details"])
    assert any("working directory" in detail for detail in check["details"])
    assert "gms-mcp setup cursor" in check["recommendation"][0]


@pytest.mark.parametrize("name", ["Cursor", "grok-shell-gms"])
def test_connection_rejects_wrong_checkout_client_and_access(project, monkeypatch, name):
    path = project / "game.yyp"
    ctx = SimpleNamespace(
        session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name=name)))
    )
    code = "cursor.read.a." + onboarding.project_code(path, "a")

    def check(value, target=path, read=True):
        return onboarding.check_connection(
            value, target, enabled=("core",) if read else ("core", "assets"), read_only=read, ctx=ctx
        )

    assert check(code) == {"ok": True, "client": "cursor", "access": "read"}
    assert check("bad")["error_code"] == "invalid_setup_code"
    assert check(code, project.parent / "game.yyp")["error_code"] == "wrong_project"
    assert check(code.replace("cursor", "codex"))["error_code"] == "wrong_client"
    assert check(code.replace("cursor", "claude-code"))["error_code"] == "wrong_client"
    assert check(code, read=False)["error_code"] == "wrong_access"
    edit_code = code.replace(".read.", ".edit.")
    monkeypatch.setenv("GMS_MCP_REQUIRE_DRY_RUN", "0")
    assert check(edit_code, read=False) == {"ok": True, "client": "cursor", "access": "edit"}
    monkeypatch.setenv("GMS_MCP_REQUIRE_DRY_RUN", "1")
    monkeypatch.delenv("GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST", raising=False)
    assert check(edit_code, read=False)["error_code"] == "wrong_access"


@pytest.mark.parametrize("name", ["grok", "grok-shell-other", "grok-shell-gms-extra"])
def test_cursor_rejects_unrelated_unified_client_names(project, name):
    path = project / "game.yyp"
    code = "cursor.read.a." + onboarding.project_code(path, "a")
    ctx = SimpleNamespace(
        session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name=name)))
    )
    result = onboarding.check_connection(code, path, enabled=("core",), read_only=True, ctx=ctx)
    assert result["error_code"] == "wrong_client"
