"""Live debugging uses only the requested project and times only the temporary build."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gms_helpers import live_debug as debug
from gms_helpers.bridge_installer import BridgeInstaller
from gms_helpers.bridge_server import CommandResult
from gms_helpers.debug_runtime import prepare_debug_snapshot
from gms_helpers.room_instance_helper import add_instance
from gms_helpers.snapshot_build import create_snapshot
from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.utils import load_json_loose, save_json_loose

COMMANDS = ["debug_instances", "debug_watch", "debug_profile"]


@pytest.fixture
def bridge(monkeypatch):
    server = SimpleNamespace(is_connected=True, hello={"protocol": 2, "commands": COMMANDS}, send_command=Mock())
    monkeypatch.setattr(debug.live_session, "get_session", lambda root: None)
    monkeypatch.setattr(debug, "get_bridge_server", Mock(return_value=server))
    return server


def reply(bridge, data):
    text = data if isinstance(data, str) else json.dumps(data)
    bridge.send_command.return_value = CommandResult("cmd", "", success=True, result=text)


def test_connected_game_tools_use_project_session_and_paginate(tmp_path, monkeypatch, bridge):
    from gms_mcp.server.tools import live_game

    registered = {}
    server = SimpleNamespace(tool=lambda: lambda fn: registered.setdefault(fn.__name__, fn))
    live_game.register(server, live_game.Context)
    monkeypatch.setattr(live_game, "_resolve_project_directory", lambda root: tmp_path)
    session = SimpleNamespace(alive=True, bridge=bridge)
    monkeypatch.setattr(debug.live_session, "get_session", lambda root: session if root == tmp_path else None)
    item = dict(id=100001.0, object_name="o_hero", x=3, y=5, depth=-100, ignored="not requested")
    reply(bridge, dict(room="rm", total=3, instances=[item]))
    page = asyncio.run(registered["gm_game_instances"](object_name="o_hero", offset=1, limit=1))
    bridge.send_command.assert_called_once_with("debug_instances o_hero -1 1 1", timeout=5)
    assert page["next_offset"] == 2 and page["instances"][0]["id"] == 100001
    assert "ignored" not in page["instances"][0]
    reply(bridge, dict(room="rm", total=1, instances=[dict(item, variable_names=["hp"])]))
    info = asyncio.run(registered["gm_game_instances"](instance_id=100001))
    assert info["next_offset"] is None and info["instances"][0]["variable_names"] == ["hp"]
    reply(bridge, {"samples": [dict(frame=0, room="rm", values=[dict(name="hp", kind="number", value=20)])]})
    sample = asyncio.run(registered["gm_game_watch"](["hp"], instance_id=100001, samples=1))
    assert sample["samples"][0]["values"][0]["value"] == 20
    assert bridge.send_command.call_args.args == ("debug_watch 100001 1 1 hp",)
    reply(bridge, dict(frame_us=[10000], target_fps=60, events=[], instrumented_events=0, partial=False))
    assert asyncio.run(registered["gm_game_profile"](frames=1))["hotspots"] == []
    debug.get_bridge_server.assert_not_called()


@pytest.mark.parametrize(
    "operation,args",
    [
        (debug.instances, ("o_player\nspawn", None, 0, 1)),
        (debug.instances, ("", None, -1, 5)),
        (debug.instances, ("", None, 0, 101)),
        (debug.watch, ([], None, 1, 1)),
        (debug.watch, (["x", "x"], None, 1, 1)),
        (debug.watch, (["x+1"], None, 1, 1)),
        (debug.watch, (["__mcp_socket"], None, 1, 1)),
        (debug.watch, (["hp"], -1, 5, 1)),
        (debug.watch, (["hp"], None, 60, 6)),
        (debug.watch, (["hp"], None, 61, 1)),
        (debug.watch, (["hp"], None, 1, 0)),
        (debug.profile, (301,)),
        (debug.profile, (0,)),
    ],
)
def test_rejects_invalid_arguments_before_contact(tmp_path, bridge, operation, args):
    assert not debug.observe(operation, tmp_path, *args)["ok"]
    bridge.send_command.assert_not_called()


def test_watch_on_installed_bridge_validates_frames_and_names(tmp_path, bridge):
    samples = [
        dict(
            frame=i,
            room="rm",
            values=[dict(name="score", kind="number", value=i), dict(name="other", kind="undefined")],
        )
        for i in (0, 3)
    ]
    reply(bridge, dict(samples=samples))
    result = debug.watch(tmp_path, ["score", "other"], None, 2, 3)
    debug.get_bridge_server.assert_called_once_with(str(tmp_path), create=False)
    assert bridge.send_command.call_args.args == ("debug_watch -1 2 3 score other",)
    assert result["instance_id"] is None and result["samples"] == samples
    with pytest.raises(ValueError, match="mismatched"):
        debug.watch(tmp_path, ["score", "other"], None, 2, 1)
    with pytest.raises(ValueError, match="mismatched"):
        debug.watch(tmp_path, ["wrong"], None, 2, 3)


def test_profile_reports_frame_pacing_and_orders_by_total_time(tmp_path, bridge):
    data = dict(
        frame_us=[30000] + [10000] * 19,
        target_fps=50,
        instrumented_events=2,
        partial=False,
        events=[
            dict(event_key="o_a/Draw_0", calls=1, total_us=1500, max_us=1500),
            dict(event_key="o_b/Step_1", calls=20, total_us=20000, max_us=1100),
        ],
    )
    reply(bridge, data)
    result = debug.profile(tmp_path, 20)
    assert (result["budget_ms"], result["over_budget"], result["mean_ms"], result["p95_ms"], result["worst_ms"]) == (
        20,
        1,
        11,
        10,
        30,
    )
    assert result["hotspots"][0] == dict(
        object_name="o_b", event="Step_1", calls=20, total_ms=20, mean_ms=1, max_ms=1.1
    )
    assert not result["partial"]
    data["events"] *= 11
    reply(bridge, data)
    top = debug.profile(tmp_path, 20)
    assert top["partial"] and len(top["hotspots"]) == 20
    data["events"][0]["calls"] = 0
    reply(bridge, data)
    assert "invalid event" in debug.observe(debug.profile, tmp_path, 20)["error"]
    assert "invalid frame" in debug.observe(debug.profile, tmp_path, 19)["error"]


def test_unavailable_and_old_endpoints_do_not_send_commands(tmp_path, bridge):
    bridge.is_connected = False
    assert "gm_game_start" in debug.observe(debug.profile, tmp_path, 2)["error"]
    bridge.is_connected = True
    for hello in (None, {"protocol": 1}, {"protocol": 2}, {"protocol": 2, "commands": ["ping"]}):
        bridge.hello = hello
        assert not debug.observe(debug.profile, tmp_path, 2)["ok"]
    bridge.send_command.assert_not_called()


def test_refusal_timeout_and_malformed_response(tmp_path, bridge):
    reply(bridge, "ERR:not_found Watched instance is no longer active")
    assert "no longer active" in debug.observe(debug.watch, tmp_path, ["x"], 100004, 1, 1)["error"]
    reply(bridge, {"samples": "malformed private payload"})
    result = debug.observe(debug.watch, tmp_path, ["x"], None, 1, 1)
    assert not result["ok"] and "private" not in result["error"]
    bridge.send_command.return_value = CommandResult("cmd", "", error="Timed out")
    assert debug.observe(debug.profile, tmp_path, 3)["error"] == "Timed out"


@pytest.fixture
def game(tmp_path):
    root = tmp_path / "source"
    create_synthetic_project(root, project_name="practice", ide_version="2024.14.3.217")
    return root


def test_timing_is_isolated_and_reuses_an_existing_bridge(game, tmp_path, capsys):
    assert BridgeInstaller(game).install()["ok"]
    add_instance("r_mcp_smoke", "__mcp_bridge", 0, 0, project_root=game)
    obj = game / "objects" / "o_hero"
    obj.mkdir()
    for name in ("Step_0", "Draw_64", "Create_0"):
        (obj / f"{name}.gml").write_text("if (!visible) exit; // preserve this")

    def source_files():
        lock = game / ".gms_mcp/locks/project-mutation.lock"
        return {p: p.read_bytes() for p in game.rglob("*") if p.is_file() and p != lock}

    before = source_files()
    with pytest.raises(ValueError, match="isolated"):
        prepare_debug_snapshot(game)
    copy = tmp_path / "copy"
    create_snapshot(game, copy)
    (copy / ".gms-mcp-snapshot").touch()
    capsys.readouterr()
    assert prepare_debug_snapshot(copy) == {"room": "r_mcp_smoke", "instrumented_events": 2}
    assert capsys.readouterr().out == ""
    assert before == source_files()
    assert not BridgeInstaller(copy).user_modified_files()
    room = load_json_loose(copy / "rooms/r_mcp_smoke/r_mcp_smoke.yy")
    assert sum(len(layer.get("instances", [])) for layer in room["layers"]) == 1
    for name in ("Step_0", "Draw_64"):
        text = (copy / "objects/o_hero" / f"{name}.gml").read_text()
        assert f'\nif (__mcp_started_us >= 0) __mcp_record("o_hero/{name}"' in text
    assert (copy / "objects/o_hero/Create_0.gml").read_bytes() == before[obj / "Create_0.gml"]


def test_debug_snapshot_can_add_layer_and_refuses_custom_bridge(game):
    (game / ".gms-mcp-snapshot").touch()
    path = game / "rooms/r_mcp_smoke/r_mcp_smoke.yy"
    room = load_json_loose(path)
    room["layers"] = []
    save_json_loose(path, room)
    assert prepare_debug_snapshot(game)["instrumented_events"] == 0
    assert load_json_loose(path)["layers"][0]["instances"][0]["objectId"]["name"] == "__mcp_bridge"
    script = game / "scripts/__mcp_log/__mcp_log.gml"
    script.write_text("// custom")
    with pytest.raises(ValueError, match="changed"):
        prepare_debug_snapshot(game)
    assert script.read_text() == "// custom"
