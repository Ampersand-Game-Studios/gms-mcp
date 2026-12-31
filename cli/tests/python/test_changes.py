"""Exercise reversible edits through the same server boundary used by clients."""

import asyncio
import json
from pathlib import Path

import pytest

from gms_helpers.synthetic_project import create_synthetic_project
from gms_mcp.gamemaker_mcp_server import build_server
from gms_mcp.server import changes
from gms_mcp.server.results import unwrap_call_tool_result

STEPS = [
    {"tool": "gm_create_object", "arguments": {"name": "o_demo"}},
    {"tool": "gm_event_add", "arguments": {"object": "o_demo", "event": "step", "template": "var _speed = 1;"}},
    {
        "tool": "gm_room_instance_add",
        "arguments": {"object_name": "o_demo", "room_name": "r_mcp_smoke", "x": 32, "y": 32},
    },
]
EVENT = "objects/o_demo/Step_0.gml"


@pytest.fixture
def game(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "Game One"
    create_synthetic_project(root, project_name="practice", ide_version="2024.14.3.217")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "assets,events,rooms,changes")
    monkeypatch.setenv("GMS_MCP_POST_MUTATION_VERIFY", "off")
    return root


def call(server, name, /, ok=True, **args):
    raw = asyncio.run(server.call_tool("gm_" + name, args))
    result = unwrap_call_tool_result(raw)
    assert result["ok"] is ok, result
    return result


def files(root: Path):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".gms_mcp" not in p.parts
    }


def test_batch_conflicts_reconnect_and_exact_restore(game, monkeypatch):
    server = build_server()
    original = files(game)
    preview = call(server, "change_preview", steps=STEPS)
    assert files(game) == original
    assert any("_speed" in f.get("diff", "") for f in preview["files"])
    key = preview["change_id"]
    assert call(server, "change_history")["changes"] == []
    yyp = game / "practice.yyp"
    yyp.write_bytes(original[yyp.name] + b" ")
    stale = call(server, "change_apply", False, change_id=key)
    assert stale["conflicts"] == [yyp.name] and files(game) == {**original, yyp.name: yyp.read_bytes()}
    yyp.write_bytes(original[yyp.name])
    with monkeypatch.context() as patched:
        patched.setenv("GMS_MCP_TOOLSETS", "changes")
        call(build_server(), "change_apply", False, change_id=key)
        patched.setenv("GMS_MCP_REQUIRE_DRY_RUN", "1")
        patched.setenv("GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST", "gm_change_apply")
        call(server, "change_apply", False, change_id=key)
    call(server, "change_apply", change_id=key)
    applied = files(game)
    assert b"o_demo" in applied["rooms/r_mcp_smoke/r_mcp_smoke.yy"]
    assert b"_speed" in applied[EVENT]
    server = build_server()
    entries = call(server, "change_history")["changes"]
    assert len(entries) == 1 and entries[0]["change_id"] == key
    assert "_speed" not in json.dumps(entries)
    assert "objects" not in (game / ".gms_mcp/edit_history.json").read_text()
    call(server, "change_apply", False, change_id=key)
    (game / EVENT).write_bytes(b"// later edit")
    assert EVENT in call(server, "change_undo", False, change_id=key)["conflicts"]
    assert files(game) == {**applied, EVENT: b"// later edit"}
    (game / EVENT).write_bytes(applied[EVENT])
    extra = (game / EVENT).with_name("mine.txt")
    extra.write_bytes(b"mine")
    call(server, "change_undo", False, change_id=key)
    extra.rename(game / "mine.txt")
    call(server, "change_undo", change_id=key)
    assert files(game) == {**original, "mine.txt": b"mine"}
    call(server, "change_undo", False, change_id=key)
    call(server, "change_redo", change_id=key)
    assert files(game) == {**applied, "mine.txt": b"mine"}


def test_failure_in_copy_and_after_real_writes(game, monkeypatch):
    server = build_server()
    original = files(game)
    call(
        server,
        "change_preview",
        False,
        steps=[STEPS[0], {"tool": "gm_event_add", "arguments": {"object": "o_missing", "event": "step"}}],
    )
    assert files(game) == original
    key = call(server, "change_preview", steps=STEPS)["change_id"]
    write = changes.atomic_write_bytes
    written = []

    def fail(path, data):
        if len(written) == 2:
            raise OSError("simulated write failure")
        write(path, data)
        written.append(path)

    monkeypatch.setattr(changes, "atomic_write_bytes", fail)
    call(server, "change_apply", False, change_id=key)
    assert len(written) == 2 and files(game) == original and not (game / "objects/o_demo").exists()
    assert not call(server, "change_history")["changes"]


def test_binary_direct_edits_and_delete(game):
    server = build_server()
    original = files(game)
    call(server, "create_sprite", name="spr_demo", frame_count=2)
    applied = files(game)
    assert any(k.endswith(".png") for k in applied)
    key = call(server, "change_history")["changes"][0]["change_id"]
    call(server, "change_undo", change_id=key)
    assert files(game) == original
    call(server, "change_redo", change_id=key)
    assert files(game) == applied
    preview = call(
        server,
        "change_preview",
        steps=[{"tool": "gm_safe_delete", "arguments": {"asset_type": "sprite", "asset_name": "spr_demo"}}],
    )
    assert any(f["action"] == "deleted" and f.get("binary") for f in preview["files"])
    call(server, "change_apply", change_id=preview["change_id"])
    assert not (game / "sprites/spr_demo").exists()
    call(server, "change_undo", change_id=preview["change_id"])
    assert files(game) == applied


def test_discovery_limits_integrity_and_scope(game, monkeypatch):
    server = build_server()
    specs = call(server, "change_tools", query="gm_event_add")["tools"]
    assert "event" in specs[0]["required"] and "project_root" not in specs[0]["arguments"]
    assert not call(server, "change_tools", query="texture")["tools"]
    for step in [{"tool": t} for t in ("gm_run", "gm_vcs_stage", "gm_change_apply", "gm_texture_group_create")] + [
        {"tool": "gm_create_object", "arguments": {"project_root": "../"}},
        {"tool": "gm_sprite_import_strip", "arguments": {"source": "../image.png"}},
        {"tool": "gm_safe_delete", "arguments": {"dry_run": True}},
    ]:
        call(server, "change_preview", False, steps=[step])
    call(server, "change_apply", False, change_id="../other")
    monkeypatch.setattr(changes, "MAX_RECORDS", 2)
    store = changes._store(game)
    keys = [
        changes._save(
            game,
            changes._record(
                game, [{"tool": "gm_create_object", "arguments": {}}], {"test": [None, {"mode": 420, "data": ""}]}
            ),
        )
        for _ in range(3)
    ]
    assert len(list(store.glob("*.json"))) == 2
    (store / (keys[-1] + ".json")).write_bytes(b"{}")
    call(server, "change_apply", False, change_id=keys[-1])
    assert not (game / "test").exists()
