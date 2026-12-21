#!/usr/bin/env python3
"""Regression tests for MCP-06 (progress/timeout), MCP-07 (startup speed/errors), and MCP-12 (BUILD_TIMEOUT)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import project_config, snapshot_build, yyp_registry  # noqa: E402
from gms_helpers.exceptions import ValidationError  # noqa: E402
from gms_helpers.path_safety import assert_project_tree_contained  # noqa: E402
from gms_mcp.server.project import _server_default_candidate  # noqa: E402
from gms_mcp.server.tools import project_registry as project_registry_tools  # noqa: E402
from gms_mcp.server.tools import snapshot as snapshot_tools  # noqa: E402


def _make_project(tmp_path: Path) -> Path:
    root = tmp_path / "game"
    (root / "scripts" / "s_demo").mkdir(parents=True)
    (root / "datafiles" / "data").mkdir(parents=True)
    (root / "datafiles" / "data" / "a.json").write_text('{"ok": true}\n', encoding="utf-8")
    (root / "scripts" / "s_demo" / "s_demo.gml").write_text("function s_demo() {}\n", encoding="utf-8")
    (root / "scripts" / "s_demo" / "s_demo.yy").write_text(
        json.dumps(
            {
                "$GMScript": "v1",
                "%Name": "s_demo",
                "isCompatibility": False,
                "isDnD": False,
                "name": "s_demo",
                "parent": {"name": "Scripts", "path": "folders/Scripts.yy"},
                "resourceType": "GMScript",
                "resourceVersion": "2.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (root / "game.yyp").write_text(
        json.dumps(
            {
                "$GMProject": "v1",
                "%Name": "game",
                "AudioGroups": [],
                "configs": {"children": [], "name": "Default"},
                "Folders": [
                    {
                        "$GMFolder": "",
                        "%Name": "Scripts",
                        "folderPath": "folders/Scripts.yy",
                        "name": "Scripts",
                        "resourceType": "GMFolder",
                        "resourceVersion": "2.0",
                    }
                ],
                "IncludedFiles": [],
                "name": "game",
                "resources": [{"id": {"name": "s_demo", "path": "scripts/s_demo/s_demo.yy"}}],
                "resourceType": "GMProject",
                "resourceVersion": "2.0",
                "RoomOrderNodes": [],
                "TextureGroups": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, *args, **kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


class _FakeContext:
    def __init__(self) -> None:
        self.progress_events: list[tuple[float, float | None, str | None]] = []

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.progress_events.append((progress, total, message))


# ----------------------------------------------------------------------
# MCP-06: Progress heartbeats & bounded timeout on gm_project_check / gm_included_file_add
# ----------------------------------------------------------------------
def test_mcp06_gm_project_check_emits_progress_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _make_project(tmp_path)
    monkeypatch.setenv("GMS_MCP_PROGRESS_HEARTBEAT_SECONDS", "0.02")
    mcp = _FakeMCP()
    project_registry_tools.register_core(mcp, _FakeContext)
    ctx = _FakeContext()

    result = asyncio.run(mcp.tools["gm_project_check"](project_root=str(root), ctx=ctx))
    assert result["ok"] is True
    assert result["counts"]["resources"] == 1
    assert len(ctx.progress_events) >= 2
    assert any("starting" in (msg or "") for _, _, msg in ctx.progress_events)
    assert any("complete" in (msg or "") for _, _, msg in ctx.progress_events)


def test_mcp06_gm_project_check_times_out_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _make_project(tmp_path)
    monkeypatch.setenv("GMS_MCP_PROGRESS_HEARTBEAT_SECONDS", "0.02")

    def slow_check(*args, **kwargs):
        cb = kwargs.get("progress_callback")
        if cb:
            cb("Scanning resources (1/1000)", 1, 1000)
        time.sleep(0.4)
        return {"ok": True}

    monkeypatch.setattr(yyp_registry, "check_registry", slow_check)
    mcp = _FakeMCP()
    project_registry_tools.register_core(mcp, _FakeContext)
    ctx = _FakeContext()

    result = asyncio.run(mcp.tools["gm_project_check"](project_root=str(root), timeout_seconds=0.1, ctx=ctx))
    assert result["ok"] is False
    assert result["status"] == "TIMED_OUT"
    assert result["error_type"] == "TimeoutError"
    assert len(ctx.progress_events) >= 2


def test_mcp06_gm_included_file_add_emits_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _make_project(tmp_path)
    monkeypatch.setenv("GMS_MCP_PROGRESS_HEARTBEAT_SECONDS", "0.02")
    mcp = _FakeMCP()
    project_registry_tools.register(mcp, _FakeContext)
    ctx = _FakeContext()

    result = asyncio.run(
        mcp.tools["gm_included_file_add"](paths=["datafiles/data/a.json"], project_root=str(root), ctx=ctx)
    )
    assert result["ok"] is True
    assert result["added"] == ["datafiles/data/a.json"]
    assert len(ctx.progress_events) >= 2


# ----------------------------------------------------------------------
# MCP-07: Fast confinement check & unexpanded env placeholder diagnostics
# ----------------------------------------------------------------------
def test_mcp07_assert_project_tree_contained_rejects_hardlink(tmp_path: Path):
    root = _make_project(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.link(outside, root / "linked.txt")
    with pytest.raises(ValidationError, match="multiply-linked"):
        assert_project_tree_contained(root)


def test_mcp07_unexpanded_project_root_placeholder_falls_back_with_warning(
    monkeypatch: pytest.MonkeyPatch,
):
    from gms_mcp.server.project import configured_project_root

    monkeypatch.setenv("GM_PROJECT_ROOT", "${CLAUDE_PROJECT_DIR}")
    candidate, notice = configured_project_root()
    assert "${CLAUDE_PROJECT_DIR}" not in str(candidate)
    assert notice is not None
    assert "GM_PROJECT_ROOT" in notice
    assert "did not expand" in notice


# ----------------------------------------------------------------------
# MCP-12: Configurable Igor build timeout & accurate BUILD_TIMEOUT reporting
# ----------------------------------------------------------------------
def test_mcp12_build_timeout_reported_as_build_timeout_even_after_compile_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = _make_project(tmp_path)
    monkeypatch.setenv("GMS_MCP_LOCK_DIR", str(tmp_path / "locks"))
    seen_timeouts: list[float] = []

    def fake_igor_timeout(command: list[str], log_path: Path, timeout_seconds: float) -> int:
        seen_timeouts.append(timeout_seconds)
        log_path.write_text(
            "Igor build started...\n"
            "Final Compile finished\n"
            "Writing texture group pages...\n"
            f"\n{snapshot_build._IGOR_TIMEOUT_MARKER}{int(timeout_seconds)}s without finishing.\n",
            encoding="utf-8",
        )
        return -9

    fake_toolchain = snapshot_build.Toolchain(
        igor=tmp_path / "Igor",
        runtime_path=tmp_path / "runtime",
        license_file=tmp_path / "licence.plist",
        prefabs_path=None,
        runtime_version="2026.1.0.28",
    )

    result = snapshot_build._run_test_pipeline(
        root,
        test_code="function agent_test_step(_f) { test_end(); }",
        label="timeout_case",
        build_timeout_seconds=2400,
        run_igor=fake_igor_timeout,
        toolchain=fake_toolchain,
    )
    assert seen_timeouts == [2400.0]
    assert result["ok"] is False
    assert result["status"] == "BUILD_TIMEOUT"
    assert "timed out after 2400s" in result["message"]
    assert "packaging step failed" not in result["message"].lower()


def test_mcp12_build_timeout_reads_project_config_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _make_project(tmp_path)
    (root / ".gms-mcp.json").write_text(json.dumps({"build": {"timeout_seconds": 3000}}), encoding="utf-8")
    assert project_config.project_setting(root, "build.timeout_seconds", 1800) == 3000

    monkeypatch.setenv("GMS_MCP_IGOR_TIMEOUT_SECONDS", "3600")
    assert project_config.project_setting(root, "build.timeout_seconds", 1800) == 3600


def test_mcp12_gm_test_run_exposes_build_timeout_seconds_parameter():
    import inspect

    mcp = _FakeMCP()
    snapshot_tools.register(mcp, _FakeContext)
    sig_test = inspect.signature(mcp.tools["gm_test_run"])
    sig_compile = inspect.signature(mcp.tools["gm_snapshot_compile"])
    assert "build_timeout_seconds" in sig_test.parameters
    assert "build_timeout_seconds" in sig_compile.parameters
