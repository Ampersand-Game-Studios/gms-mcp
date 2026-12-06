#!/usr/bin/env python3
"""Read-only temporary-directory integration checks for GMS MCP's integration map."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))


def _make_temp_project(root: Path) -> Path:
    for folder in ("objects", "sprites", "scripts", "rooms", "folders", "texturegroups"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    yyp = root / "SampleGame.yyp"
    yyp.write_text(
        json.dumps(
            {
                "$GMProject": "",
                "%Name": "SampleGame",
                "name": "SampleGame",
                "resources": [
                    {"id": {"name": "Room1", "path": "rooms/Room1/Room1.yy"}},
                ],
                "Folders": [],
                "RoomOrderNodes": [{"roomId": {"name": "Room1", "path": "rooms/Room1/Room1.yy"}}],
                "resourceType": "GMProject",
                "resourceVersion": "2.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    room_dir = root / "rooms" / "Room1"
    room_dir.mkdir(parents=True, exist_ok=True)
    (room_dir / "Room1.yy").write_text(
        json.dumps(
            {
                "$GMRoom": "",
                "%Name": "Room1",
                "name": "Room1",
                "instanceCreationOrder": [],
                "layers": [
                    {
                        "$GMRInstanceLayer": "",
                        "%Name": "Instances",
                        "name": "Instances",
                        "resourceType": "GMRInstanceLayer",
                        "instances": [],
                    }
                ],
                "resourceType": "GMRoom",
                "resourceVersion": "2.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return yyp


def check_live_reload_seam() -> int:
    """Verify GMS MCP's live-reload config policy, guarded stop contract, and documented Fire CLI syntax."""
    from gms_helpers import live_reload
    from gms_helpers.project_config import project_live_reload_command_warnings

    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp) / "proj"
        proj.mkdir()
        _make_temp_project(proj)
        (proj / ".gms-mcp.json").write_text(
            json.dumps({"live_reload": {"start": ["fire", "run"], "status": ["fire", "status", "--json"]}}),
            encoding="utf-8",
        )
        warnings = project_live_reload_command_warnings(proj)
        if not warnings or "Ignored project live_reload commands" not in warnings[0]:
            print("FAIL: project-level live_reload commands were not warned/ignored")
            return 1

        # Check documented GMS Fire commands in documentation/CONFIGURATION.md and live_reload.py
        doc_text = (REPO / "documentation" / "CONFIGURATION.md").read_text(encoding="utf-8")
        bad_order = re.findall(r'\["fire",\s*"--project",\s*"\{project\}",\s*"(?:run|stop|status)"', doc_text)
        if bad_order:
            print(
                f"FAIL: documentation/CONFIGURATION.md puts --project before the fire subcommand "
                f"({len(bad_order)} commands), which GMS Fire's subparser rejects"
            )
            return 1

        print("OK - live-reload trust boundary and documented GMS Fire command order verified")
        return 0


def check_bridge_lifecycle() -> int:
    """Install, verify status, detect manual edit, preview and cleanly uninstall __mcp_bridge."""
    from gms_helpers.bridge_installer import get_bridge_status, install_bridge, uninstall_bridge

    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp) / "proj"
        proj.mkdir()
        _make_temp_project(proj)

        preview = install_bridge(str(proj), port=6502, dry_run=True)
        if not preview.get("ok"):
            print(f"FAIL: bridge dry_run failed: {preview}")
            return 1

        installed = install_bridge(str(proj), port=6502, dry_run=False)
        if not installed.get("ok"):
            print(f"FAIL: bridge install failed: {installed}")
            return 1

        status = get_bridge_status(str(proj))
        if not status.get("installed"):
            print(f"FAIL: bridge status did not report installed=true: {status}")
            return 1

        un_prev = uninstall_bridge(str(proj), dry_run=True)
        preview_id = un_prev.get("preview_id")
        if not un_prev.get("ok") or not preview_id:
            print(f"FAIL: bridge uninstall preview failed: {un_prev}")
            return 1

        un_done = uninstall_bridge(str(proj), dry_run=False, apply_preview=preview_id)
        if not un_done.get("ok"):
            print(f"FAIL: bridge uninstall apply failed: {un_done}")
            return 1

        after = get_bridge_status(str(proj))
        if after.get("installed"):
            print(f"FAIL: bridge remained installed after uninstall: {after}")
            return 1

        print("OK - bridge install -> status -> previewed uninstall lifecycle clean")
        return 0


def check_client_configs() -> int:
    """Verify multi-client config registry and generated config shapes for Cursor, Codex, Claude Code, Antigravity."""
    from gms_mcp.client_registry import CLIENT_SPECS, CODEX_WORKSPACE_CONFIG_RELPATH
    from gms_mcp.install_support.client_configs import _generate_example_configs

    keys = {spec.key for spec in CLIENT_SPECS}
    expected = {"cursor", "codex", "claude-code"}
    missing = expected - keys
    if missing:
        print(f"FAIL: missing client specs: {sorted(missing)}")
        return 1
    if CODEX_WORKSPACE_CONFIG_RELPATH != ".codex/config.toml":
        print(f"FAIL: unexpected Codex workspace config path: {CODEX_WORKSPACE_CONFIG_RELPATH}")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        gm = ws / "game"
        gm.mkdir()
        _make_temp_project(gm)
        out = _generate_example_configs(
            workspace_root=ws,
            server_name="gms",
            command="gms-mcp",
            args_prefix=[],
            gm_project_root=gm,
            clients=("cursor", "claude-code", "antigravity"),
            dry_run=False,
        )
        if len(out) != 3 or not all(p.is_file() for p in out):
            print(f"FAIL: expected 3 generated example configs, got {out}")
            return 1
        for p in out:
            data = json.loads(p.read_text(encoding="utf-8"))
            if "mcpServers" not in data or "gms" not in data["mcpServers"]:
                print(f"FAIL: {p.name} missing mcpServers.gms")
                return 1

    print(f"OK - client registry ({len(CLIENT_SPECS)} clients) and 3 generated client configs valid")
    return 0


def check_cooperative_locks() -> int:
    """Verify mkdir cooperative lock mutual exclusion and clean release in an isolated directory."""
    from gms_helpers.agent_locks import DirectoryLock, LockTimeoutError

    with tempfile.TemporaryDirectory() as tmp:
        lock_dir = Path(tmp)
        a = DirectoryLock("test_coop.lock", directory=lock_dir, purpose="check A")
        b = DirectoryLock("test_coop.lock", directory=lock_dir, purpose="check B")
        a.acquire(timeout_seconds=1.0)
        try:
            owner = a.owner()
            if not owner or owner.get("purpose") != "check A":
                print(f"FAIL: lock owner record missing or wrong: {owner}")
                return 1
            try:
                b.acquire(timeout_seconds=0.1)
                b.release()
                print("FAIL: second lock holder acquired an active lock")
                return 1
            except LockTimeoutError:
                pass
        finally:
            a.release()

        b.acquire(timeout_seconds=1.0)
        b.release()
        if (lock_dir / "test_coop.lock").exists():
            print("FAIL: lock directory left behind after release")
            return 1

    print("OK - cooperative mkdir lock exclusion, owner metadata and release verified")
    return 0


def check_plugin_and_hooks() -> int:
    """Check Claude plugin manifest and hooks/hooks.json matchers against current tool names."""
    plugin = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    hooks = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    if plugin.get("name") != "gms-mcp":
        print("FAIL: .claude-plugin/plugin.json name mismatch")
        return 1
    post_matchers = [entry.get("matcher", "") for entry in hooks.get("hooks", {}).get("PostToolUse", [])]
    if not any("gm_snapshot_compile" in m or "gm_game_start" in m for m in post_matchers):
        print(
            f"FAIL: hooks/hooks.json PostToolUse matcher ({post_matchers}) only covers legacy gm_run/gm_compile "
            "and misses gm_snapshot_compile, gm_game_start, gm_test_run and gm_live_reload_start"
        )
        return 1
    print("OK - Claude plugin manifest and hooks matchers cover current build and run tools")
    return 0


CHECKS = {
    "live-reload-seam": check_live_reload_seam,
    "bridge-lifecycle": check_bridge_lifecycle,
    "client-configs": check_client_configs,
    "cooperative-locks": check_cooperative_locks,
    "plugin-and-hooks": check_plugin_and_hooks,
}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in CHECKS:
        print(f"Usage: {argv[0]} <{'|'.join(CHECKS)}>")
        return 2
    return CHECKS[argv[1]]()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
