"""scripts/audit_codex_workspace_mcp.sh accepts the workspace config gms-mcp-init writes (code BUILRT-03)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gms_mcp.install_support.client_configs import _make_codex_mcp_config

AUDIT = PROJECT_ROOT / "scripts" / "audit_codex_workspace_mcp.sh"

# A POSIX shell tool; on Windows `bash` is usually the WSL launcher, not a shell that can run it.
pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _repo_with_project(tmp_path: Path) -> tuple[Path, Path]:
    scan = tmp_path / "scan"
    repo = scan / "MyGame"
    (repo / ".git").mkdir(parents=True)
    (repo / "game").mkdir()
    (repo / "game" / "MyGame.yyp").write_text("{}", encoding="utf-8")
    (repo / ".codex").mkdir()
    return scan, repo


def _audit(scan: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(AUDIT), "--scan-root", str(scan), "--global-config", str(tmp_path / "missing.toml")],
        capture_output=True,
        text=True,
        check=False,
    )


def test_audit_passes_the_installer_written_relative_root(tmp_path):
    scan, repo = _repo_with_project(tmp_path)
    config = _make_codex_mcp_config(
        server_name="gms",
        command="gms-mcp",
        args=[],
        gm_project_root=repo / "game",
        workspace_root=repo,
    )
    assert 'GM_PROJECT_ROOT = "game"' in config
    (repo / ".codex" / "config.toml").write_text(config + "\n", encoding="utf-8")

    result = _audit(scan, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[OK] GM_PROJECT_ROOT matches discovered project dir:" in result.stdout


def test_audit_resolves_a_relative_root_from_the_workspace_without_cwd(tmp_path):
    scan, repo = _repo_with_project(tmp_path)
    (repo / ".codex" / "config.toml").write_text(
        '[mcp_servers.gms]\ncommand = "gms-mcp"\n\n[mcp_servers.gms.env]\nGM_PROJECT_ROOT = "game"\n',
        encoding="utf-8",
    )

    assert _audit(scan, tmp_path).returncode == 0


def test_audit_still_fails_a_root_that_does_not_exist(tmp_path):
    scan, repo = _repo_with_project(tmp_path)
    (repo / ".codex" / "config.toml").write_text(
        f'[mcp_servers.gms]\ncommand = "gms-mcp"\ncwd = "{repo.as_posix()}"\n\n'
        '[mcp_servers.gms.env]\nGM_PROJECT_ROOT = "missing"\n',
        encoding="utf-8",
    )

    result = _audit(scan, tmp_path)

    assert result.returncode == 1
    assert "[FAIL] GM_PROJECT_ROOT does not exist on disk: missing (resolved from" in result.stdout
