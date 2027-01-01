"""Bounded, read-only observations from a project's authenticated game endpoint."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, FiniteFloat, ValidationError

from . import live_session
from .bridge_server import get_bridge_server


class _Instance(BaseModel):
    id: int
    object_name: str
    x: FiniteFloat
    y: FiniteFloat
    depth: FiniteFloat
    variable_names: list[str] | None = None
    truncated: bool | None = None


class _Page(BaseModel):
    room: str
    total: int
    instances: list[_Instance]


class _Value(BaseModel):
    name: str
    kind: str
    value: str | bool | FiniteFloat | None = None
    truncated: bool | None = None


class _Sample(BaseModel):
    frame: int
    room: str
    values: list[_Value]


class _Watch(BaseModel):
    samples: list[_Sample]


class _Event(BaseModel):
    event_key: str
    calls: int
    total_us: FiniteFloat
    max_us: FiniteFloat


class _Profile(BaseModel):
    frame_us: list[FiniteFloat]
    target_fps: FiniteFloat
    instrumented_events: int
    events: list[_Event]
    partial: bool


def _identifier(name: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z_]\w{0,127}", name, re.ASCII)) and not name.startswith("__mcp_")


def _target(instance_id: int | None) -> int:
    if instance_id is None:
        return -1
    if not 0 <= instance_id < 2**53:
        raise ValueError("Use a non-negative instance ID from gm_game_instances.")
    return instance_id


def _request(root: Path, command: str, frames: int = 0) -> Any:
    session = live_session.get_session(root)
    bridge = session.bridge if session and session.alive else get_bridge_server(str(root), create=False)
    if not bridge or not bridge.is_connected:
        raise ValueError("Connect with gm_game_start(debug=true) on macOS or gm_run with the updated bridge enabled.")
    hello = bridge.hello or {}
    problem = live_session.endpoint_problem(hello)
    if problem:
        raise ValueError(problem)
    commands = hello.get("commands")
    if not isinstance(commands, list) or command.split()[0] not in commands:
        raise ValueError("This game lacks live debugging. Restart with gm_game_start(debug=true) or update the bridge.")
    response = bridge.send_command(command, timeout=5 + frames / 15)
    if not response.success:
        raise ValueError(response.error or "The game did not answer. Check that it is running and unpaused.")
    reply = live_session.parse_bridge_result(response.result)
    if not reply["ok"]:
        raise ValueError(reply["error"])
    return reply.get("data")


def instances(root: Path, object_name: str, instance_id: int | None, offset: int, limit: int) -> dict:
    if object_name and not _identifier(object_name):
        raise ValueError("Use a single object asset name.")
    if not 0 <= offset <= 2**31 - 1 or not 1 <= limit <= 100:
        raise ValueError("Use a non-negative offset and a limit of 1–100.")
    command = f"debug_instances {object_name or '-'} {_target(instance_id)} {offset} {limit}"
    page = _Page.model_validate(_request(root, command))
    end = offset + len(page.instances)
    return {
        "ok": True,
        **page.model_dump(exclude_none=True),
        "offset": offset,
        "next_offset": end if end < page.total else None,
    }


def watch(root: Path, variables: list[str], instance_id: int | None, samples: int, interval_frames: int) -> dict:
    if not 1 <= len(variables) <= 8 or len(set(variables)) != len(variables) or not all(map(_identifier, variables)):
        raise ValueError("Watch 1–8 distinct variable names. Expressions and bridge internals are unavailable.")
    span = 1 + (samples - 1) * interval_frames
    if not 1 <= samples <= 60 or not 1 <= interval_frames <= 300 or span > 300:
        raise ValueError("Use 1–60 samples spanning at most 300 frames with a 1–300 frame interval.")
    command = f"debug_watch {_target(instance_id)} {samples} {interval_frames} {' '.join(variables)}"
    result = _Watch.model_validate(_request(root, command, span))
    if len(result.samples) != samples or any(
        row.frame != i * interval_frames or [v.name for v in row.values] != variables
        for i, row in enumerate(result.samples)
    ):
        raise ValueError("The game returned incomplete or mismatched variable samples.")
    return {"ok": True, "instance_id": instance_id, **result.model_dump(exclude_none=True)}


def profile(root: Path, frames: int) -> dict:
    if not 1 <= frames <= 300:
        raise ValueError("Profile 1–300 frames.")
    result = _Profile.model_validate(_request(root, f"debug_profile {frames}", frames))
    times = sorted(result.frame_us)
    if len(times) != frames or times[0] < 0 or result.target_fps <= 0:
        raise ValueError("The game returned invalid frame timings.")
    budget = 1_000_000 / result.target_fps
    hotspots = []
    for row in sorted(result.events, key=lambda row: row.total_us, reverse=True):
        obj, sep, event = row.event_key.partition("/")
        if not sep or row.calls < 1 or not 0 <= row.max_us <= row.total_us:
            raise ValueError("The game returned invalid event timings.")
        hotspots.append(
            {
                "object_name": obj,
                "event": event,
                "calls": row.calls,
                "total_ms": row.total_us / 1000,
                "mean_ms": round(row.total_us / row.calls / 1000, 6),
                "max_ms": row.max_us / 1000,
            }
        )
    return {
        "ok": True,
        "frames": frames,
        "target_fps": result.target_fps,
        "budget_ms": round(budget / 1000, 4),
        "mean_ms": round(sum(times) / frames / 1000, 4),
        "p95_ms": times[math.ceil(frames * 0.95) - 1] / 1000,
        "worst_ms": times[-1] / 1000,
        "over_budget": sum(t > budget for t in times),
        "instrumented_events": result.instrumented_events,
        "hotspots": hotspots[:20],
        "partial": result.partial or len(hotspots) > 20,
    }


def observe(operation, *args) -> dict:
    try:
        return operation(*args)
    except ValidationError:
        return {"ok": False, "error": "Unexpected debug response. Check the bridge version and restart the game."}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
