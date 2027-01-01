"""Frame-driven debugging in the bridge and optional snapshot-only event timing."""

from __future__ import annotations

import re
from pathlib import Path

from .utils import atomic_write_text, find_yyp, load_json_loose


def prepare_debug_snapshot(root: Path) -> dict:
    """Install into the isolated copy, respecting the installer's edited-asset guard."""
    from .bridge_installer import BRIDGE_OBJECT_NAME, BridgeInstaller
    from .room_instance_helper import _find_room_file, _iter_layers, _load_room_data, add_instance
    from .room_layer_helper import add_layer

    if not (root / ".gms-mcp-snapshot").is_file():
        raise ValueError("Live debugging requires an isolated snapshot.")
    order = (load_json_loose(find_yyp(root)) or {}).get("RoomOrderNodes")
    if not order:
        raise ValueError("Set a starting room before launching a debug build.")
    room = order[0]["roomId"]["name"]
    layers = list(_iter_layers(_load_room_data(_find_room_file(room, root)).get("layers", [])))
    count = 0
    for path in (root / "objects").glob("*/*.gml"):
        name = path.parent.name
        if name == BRIDGE_OBJECT_NAME or not re.fullmatch(r"(Step|Draw)_\d+", path.stem):
            continue
        code = path.read_text(encoding="utf-8-sig")
        if "__mcp_started_us" in code or not re.fullmatch(r"\w+", name):
            raise ValueError(f"Cannot safely time {path.relative_to(root)}.")
        # Never wrap user code in a function or change exit/return behaviour.
        atomic_write_text(
            path,
            "var __mcp_started_us = global.__mcp_profile_active ? get_timer() : -1;\n"
            + code
            + f'\nif (__mcp_started_us >= 0) __mcp_record("{name}/{path.stem}", get_timer() - __mcp_started_us);\n',
        )
        count += 1

    result = BridgeInstaller(root, instrumented_events=count).install(quiet=True)
    if not result["ok"]:
        raise ValueError(result["error"])
    if not any(
        BridgeInstaller._is_bridge_instance(item)
        for layer in layers
        for item in layer.get("instances", [])
        if isinstance(item, dict)
    ):
        target = next((layer["name"] for layer in layers if layer.get("resourceType") == "GMRInstanceLayer"), None)
        if target is None:
            target = "__mcp_instances"
            add_layer(room, target, project_root=root, quiet=True)
        add_instance(room, BRIDGE_OBJECT_NAME, 0, 0, target, project_root=root, quiet=True)

    return {"room": room, "instrumented_events": count}


DEBUG_GML = r"""
global.__mcp_job = undefined;
global.__mcp_profile_active = false;
global.__mcp_timings = {};

function __mcp_record(_key, _elapsed) {
    var _row = global.__mcp_timings[$ _key];
    if (is_undefined(_row)) {
        if (global.__mcp_keys >= 512) {
            global.__mcp_partial = true;
            return;
        }
        _row = {event_key: _key, calls: 0, total_us: 0, max_us: 0};
        global.__mcp_timings[$ _key] = _row;
        global.__mcp_keys++;
    }
    _row.calls++;
    _row.total_us += _elapsed;
    _row.max_us = max(_row.max_us, _elapsed);
}

function __mcp_instances(_object, _id, _offset, _limit) {
    var _rows = [], _total = 0;
    for (var _i = 0; _i < instance_count; _i++) {
        var _inst = instance_id_get(_i);
        if (_inst.object_index == __mcp_bridge) continue;
        var _num = real(_inst.id);
        if (_id != -1 && _num != _id) continue;
        var _name = object_get_name(_inst.object_index);
        if (_object != "-" && _name != _object) continue;
        if (_total++ < _offset || array_length(_rows) >= _limit) continue;
        var _row = {id: _num, object_name: _name, x: _inst.x, y: _inst.y, depth: _inst.depth};
        if (_id != -1) {
            var _names = variable_instance_get_names(_inst);
            _row.variable_names = [];
            array_copy(_row.variable_names, 0, _names, 0, min(array_length(_names), 256));
            _row.truncated = array_length(_names) > 256;
        }
        array_push(_rows, _row);
    }
    if (_id != -1 && _total == 0) return "ERR:not_found No matching live instance";
    return json_stringify({room: room_get_name(room), total: _total, instances: _rows});
}

function __mcp_debug_request(_args, _cmd) {
    var _action = _args[0], _n = array_length(_args);
    for (var _i = 1; _i < _n; _i++) {
        if (string_length(_args[_i]) > 128 || string_pos("__mcp_", _args[_i]) == 1) return "ERR:invalid Invalid name";
    }
    if (_action == "debug_instances" && _n == 5) {
        var _offset = floor(real(_args[3])), _limit = floor(real(_args[4]));
        if (_offset < 0 || _limit < 1 || _limit > 100) return "ERR:invalid Invalid page";
        return __mcp_instances(_args[1], real(_args[2]), _offset, _limit);
    }
    if (!is_undefined(global.__mcp_job)) return "ERR:busy Another sample is in progress";
    if (_action == "debug_profile" && _n == 2) {
        var _frames = floor(real(_args[1]));
        if (_frames < 1 || _frames > 300) return "ERR:invalid Invalid frame count";
        global.__mcp_job = {cmd: _cmd, profiling: true, remaining: _frames, rows: []};
        return undefined;
    }
    if (_action == "debug_watch" && _n >= 5 && _n <= 12) {
        var _count = floor(real(_args[2])), _interval = floor(real(_args[3]));
        if (_count < 1 || _count > 60 || _interval < 1 || _interval > 300 || (_count-1)*_interval > 299) return "ERR:invalid Invalid sample range";
        global.__mcp_job = {cmd: _cmd, profiling: false, target: real(_args[1]), args: _args,
            remaining: _count, frame: 0, interval: _interval, rows: []};
        return undefined;
    }
    return "ERR:invalid Invalid debug command";
}

function __mcp_debug_sample(_job) {
    if (_job.profiling) {
        if (!global.__mcp_profile_active) {
            global.__mcp_timings = {};
            global.__mcp_keys = 0;
            global.__mcp_partial = false;
            global.__mcp_profile_active = true;
            return undefined;
        }
        array_push(_job.rows, delta_time);
        _job.remaining--;
        if (_job.remaining > 0) return undefined;
        global.__mcp_profile_active = false;
        var _events = [], _keys = variable_struct_get_names(global.__mcp_timings);
        for (var _k = 0; _k < array_length(_keys); _k++) {
            array_push(_events, global.__mcp_timings[$ _keys[_k]]);
        }
        return json_stringify({frame_us: _job.rows, target_fps: game_get_speed(gamespeed_fps),
            instrumented_events: global.__mcp_event_count, events: _events, partial: global.__mcp_partial});
    }
    var _target = _job.target;
    if (_target != -1) {
        var _found = false;
        for (var _i = 0; _i < instance_count; _i++) {
            var _inst = instance_id_get(_i);
            if (real(_inst.id) == _target && _inst.object_index != __mcp_bridge) {
                _target = _inst;
                _found = true;
                break;
            }
        }
        if (!_found) return "ERR:not_found Watched instance is no longer active";
    }
    var _frame = _job.frame++;
    if (_frame mod _job.interval != 0) return undefined;
    var _values = [];
    for (var _j = 4; _j < array_length(_job.args); _j++) {
        var _name = _job.args[_j];
        var _v = (_job.target == -1) ? variable_global_get(_name) : variable_instance_get(_target, _name);
        var _item = {name: _name, kind: typeof(_v)};
        if (is_string(_v)) {
            _item.value = string_copy(_v, 1, 128);
            _item.truncated = string_length(_v) > 128;
        } else if (is_numeric(_v) || is_bool(_v)) {
            _item.value = _v;
        }
        array_push(_values, _item);
    }
    array_push(_job.rows, {frame: _frame, room: room_get_name(room), values: _values});
    _job.remaining--;
    if (_job.remaining > 0) return undefined;
    return json_stringify({samples: _job.rows});
}

function __mcp_debug_tick() {
    var _answer;
    try {
        _answer = __mcp_debug_sample(global.__mcp_job);
    } catch (_err) {
        _answer = "ERR:sample_failed Could not read the requested live data";
    }
    if (!is_undefined(_answer)) {
        var _cmd = global.__mcp_job.cmd;
        global.__mcp_job = undefined;
        global.__mcp_profile_active = false;
        __mcp_send_response(_cmd, _answer);
    }
}
"""
