"""Frame-based gameplay scenarios for the isolated VM test runner."""

from __future__ import annotations

import json
import math
import re
import tempfile
from pathlib import Path
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import run_status
from .gml_index.scanner import GMLScanner
from .snapshot_build import SnapshotError, runs_directory, safe_label
from .utils import atomic_write_text

# Physical recording only samples game controls while the game has focus. Never
# read text, clipboard, global keyboard state, or arbitrary key codes.
DIRECTIONS = "vk_left vk_right vk_up vk_down vk_space vk_enter vk_shift vk_control".split()
MOUSE = "mb_left mb_right mb_middle".split()
BUTTONS = (
    "gp_face1 gp_face2 gp_face3 gp_face4 gp_shoulderl gp_shoulderr gp_start gp_padu gp_padd gp_padl gp_padr".split()
)
AXES = "gp_axislh gp_axislv gp_axisrh gp_axisrv".split()
KEYS = DIRECTIONS + ["vk_escape", "vk_tab", "vk_alt"] + list("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
CONTROLS = set(KEYS + MOUSE + BUTTONS)
MAX_FRAMES = 600
MAX_IMAGES = 60
_NAME = r"^[a-zA-Z_][a-zA-Z0-9_]{0,127}$"


class Check(BaseModel):
    """Compare room, a global, or a field of a named object after the step's last frame."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    variable: str = Field(pattern=_NAME, description="Global or instance field name. Use room to check the room name.")
    object_name: str | None = Field(default=None, pattern=_NAME)
    index: int = Field(default=0, ge=0, le=100000, description="Zero-based matching instance in active instance order.")
    op: Literal["==", "!=", ">", ">=", "<", "<="] = "=="
    expected: bool | int | float | str

    @model_validator(mode="after")
    def validate_check(self):
        if (self.index and not self.object_name) or self.variable.startswith(("__mcp_", "__agent_", "__pt_")):
            raise ValueError("Use a game field and specify an object when selecting an instance index.")
        if isinstance(self.expected, str):
            if len(self.expected) > 128 or not self.expected.isprintable():
                raise ValueError("Expected strings must be printable and at most 128 characters.")
        if type(self.expected) in (bool, str) and self.op not in ("==", "!="):
            raise ValueError("Ordered comparisons require a number.")
        if isinstance(self.expected, int) and abs(self.expected) >= 2**53:
            raise ValueError("Integer exceeds the exact VM range.")
        return self


class Step(BaseModel):
    """Full state for consecutive frames. Omitted controls are released."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    frames: int = Field(ge=1, le=MAX_FRAMES)
    held: list[str] = Field(
        default_factory=list, max_length=32, description="A–Z, 0–9, vk_right, mb_left, gp_face1, etc."
    )
    mouse_x: float = Field(default=0, ge=-1e6, le=1e6)
    mouse_y: float = Field(default=0, ge=-1e6, le=1e6)
    axes: dict[str, float] = Field(
        default_factory=dict, description="Gamepad 0 stick axes gp_axislh/lv/rh/rv, from -1 to 1."
    )
    checks: list[Check] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_step(self):
        if len(set(self.held)) != len(self.held) or not set(self.held) <= CONTROLS:
            raise ValueError("Use distinct supported game controls, e.g. vk_right, A, mb_left, gp_face1.")
        if not self.axes.keys() <= set(AXES) or any(abs(value) > 1 for value in self.axes.values()):
            raise ValueError("Use gp_axislh, gp_axislv, gp_axisrh or gp_axisrv with values from -1 to 1.")
        return self


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = 1
    lead_frames: int = Field(default=0, ge=0, le=300)
    steps: list[Step] = Field(min_length=1, max_length=MAX_FRAMES)

    @model_validator(mode="after")
    def validate_length(self):
        if self.frames > MAX_FRAMES or sum(len(step.checks) for step in self.steps) > 100:
            raise ValueError("A scenario supports at most 600 frames and 100 checks.")
        return self

    @property
    def frames(self) -> int:
        return sum(step.frames for step in self.steps)


def load_scenario(root: Path, label: str) -> Scenario:
    if safe_label(label) != label:
        raise ValueError("Use the exact label returned by gm_playtest.")
    path = runs_directory(root, label) / "scenario.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("No safe scenario.json for this label. Record or run a scenario first.")
    try:
        return Scenario.model_validate_json(path.read_bytes())
    except ValidationError:
        raise ValueError("Invalid saved playtest scenario.") from None


def _input_functions() -> dict[str, str]:
    functions = {}
    for stem, group, args in (
        ("keyboard_check", "keys", "_code"),
        ("mouse_check_button", "mouse", "_code"),
        ("gamepad_button_check", "pad", "_device, _code"),
    ):
        match = {"keys": "__pt_key", "mouse": "__pt_button", "pad": "array_contains"}[group]
        now = f"{match}(global.__pt_now.{group}, _code)"
        before = f"{match}(global.__pt_before.{group}, _code)"
        for suffix, expr in (("", now), ("_pressed", f"{now} && !{before}"), ("_released", f"!{now} && {before}")):
            if group == "pad":
                expr = f"_device == 0 && {expr}"
            functions[stem + suffix] = f"({args}) {{ return {expr}; }}"
    for suffix in ("", "_pressed", "_released"):
        functions["device_mouse_check_button" + suffix] = (
            "(_device, _code) { return _device == 0 && __pt_mouse_check_button" + suffix + "(_code); }"
        )
    for coord in ("x", "y"):
        functions["device_mouse_" + coord] = (
            "(_device) { return _device == 0 ? global.__pt_now.mouse_" + coord + " : 0; }"
        )
    functions["keyboard_check_direct"] = functions["keyboard_check"]
    functions["gamepad_button_value"] = "(_device, _code) { return __pt_gamepad_button_check(_device, _code) ? 1 : 0; }"
    functions["gamepad_axis_value"] = (
        "(_device, _axis) { var _i = array_get_index(global.__pt_axes, _axis); return (_device == 0 && _i >= 0) ? global.__pt_now.sticks[_i] : 0; }"
    )
    functions["gamepad_is_connected"] = "(_device) { return _device == 0; }"
    functions["gamepad_get_device_count"] = "() { return 1; }"
    return functions


FUNCTIONS = _input_functions()
_INPUT = re.compile(r"\b(?:" + "|".join(FUNCTIONS) + r")\b(?=\s*\()|\bmouse_[xy]\b")


def redirect_inputs(snapshot: Path) -> int:
    """Change polling calls only in the copy, before adding our own recorder."""
    if (snapshot / ".git").exists() or not (snapshot / ".gms-mcp-snapshot").is_file():
        raise SnapshotError("Playtesting requires an isolated snapshot.")
    count = 0
    for folder in ("objects", "scripts", "rooms", "timelines"):
        for path in (snapshot / folder).rglob("*.gml"):
            source = path.read_text(encoding="utf-8-sig")
            masked = GMLScanner.mask_comments_and_strings(source)
            if re.search(r"\b__pt_\w+", masked):
                raise SnapshotError(f"Reserved playtest prefix __pt_ in {path.relative_to(snapshot)}.")
            parts = []
            start = 0
            for match in _INPUT.finditer(masked):
                token = match.group()
                if masked[start : match.start()].rstrip().endswith("."):
                    continue
                if (
                    token in ("mouse_x", "mouse_y")
                    and re.match(r"\s*:", masked[match.end() :])
                    and masked[start : match.start()].rstrip().endswith(("{", ","))
                ):
                    continue
                parts.extend(
                    (
                        source[start : match.start()],
                        "global.__pt_now." + token if token in ("mouse_x", "mouse_y") else "__pt_" + token,
                    )
                )
                start = match.end()
                count += 1
            if parts:
                atomic_write_text(path, "".join(parts) + source[start:])
    return count


def _state(step: Step) -> dict:
    return {
        "frames": step.frames,
        "keys": [v for v in step.held if v in KEYS],
        "mouse": [v for v in step.held if v in MOUSE],
        "pad": [v for v in step.held if v in BUTTONS],
        "mouse_x": step.mouse_x,
        "mouse_y": step.mouse_y,
        "sticks": [step.axes.get(a, 0) for a in AXES],
        "checks": [c.model_dump(exclude_none=True) | {"object_name": c.object_name or ""} for c in step.checks],
    }


def _literal(value: Any) -> str:
    # GML verbatim strings cannot escape the delimiter. Encode it inside JSON.
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).replace("'", r"\u0027")
    return "json_parse(@'" + data + "', undefined, true)"


def _codes(names: Sequence[str]) -> str:
    return "[" + ",".join(f'ord("{v}")' if len(v) == 1 else v for v in names) + "]"


class Playtest:
    def __init__(
        self,
        root: Path,
        steps: list[Step] | None,
        replay_label: str,
        record_frames: int,
        capture_every: int,
        final_checks: list[Check] | None = None,
    ):
        if sum((steps is not None, bool(replay_label), record_frames != 0)) != 1:
            raise ValueError("Provide exactly one of steps, replay_label or record_frames.")
        if not 0 <= record_frames <= MAX_FRAMES:
            raise ValueError("Record 1–600 game frames.")
        self.recording = bool(record_frames)
        self.scenario = (
            load_scenario(root, replay_label)
            if replay_label
            else Scenario(steps=steps if steps is not None else [Step(frames=record_frames)])
        )
        if final_checks:
            if self.recording:
                raise ValueError("Add final_checks when replaying the recording.")
            last = self.scenario.steps[-1]
            replacement = Step.model_validate({**last.model_dump(), "checks": [*last.checks, *final_checks]})
            self.scenario = Scenario(
                lead_frames=self.scenario.lead_frames, steps=[*self.scenario.steps[:-1], replacement]
            )
        self.frames = self.scenario.frames
        if not 0 <= capture_every <= self.frames or (capture_every and self.frames // capture_every > MAX_IMAGES):
            raise ValueError("Use capture_every=0 or an interval giving 1–60 screenshots.")
        self.interval = capture_every

    def code(self) -> str:
        setup = [
            f"global.__pt_lead = {self.scenario.lead_frames};",
            f"global.__pt_key_count = {len(DIRECTIONS)};",
            f"global.__pt_record = {str(self.recording).lower()};",
            f"global.__pt_interval = {self.interval};",
            f"global.__pt_limit = {self.frames};",
            f"global.__pt_axes = {_codes(AXES)};",
            f"global.__pt_steps = {_literal([_state(step) for step in self.scenario.steps])};",
            f"global.__pt_now = {_literal(_state(Step(frames=1)))};",
            *(f"function __pt_{name}{body}" for name, body in FUNCTIONS.items()),
        ]
        for group, names in (("keys", KEYS), ("mouse", MOUSE), ("pad", BUTTONS)):
            setup.extend(
                [f"global.__pt_{group}_codes = {_codes(names)};", f"global.__pt_{group}_names = {_literal(names)};"]
            )
        return "\n".join(setup) + "\n" + RUNTIME

    def finish(self, root: Path, directory: Path, result: dict, shots: list[Path], log: Path) -> None:
        # Save even a failed assertion so the exact same case can exercise a fix.
        checks = sum(len(step.checks) for step in self.scenario.steps)
        fps, complete, recorded = _observations(log, self.frames, checks, self.recording)
        if recorded:
            self.scenario = recorded
        target = directory / "scenario.json"
        if target.is_symlink():
            raise SnapshotError("Refusing a linked scenario file.")
        run_status._write_json(
            target,
            {
                "version": 1,
                "lead_frames": self.scenario.lead_frames,
                "steps": [step.model_dump(exclude_defaults=True) for step in self.scenario.steps],
            },
        )
        result.update(
            scenario_file=target.relative_to(root).as_posix(),
            frames=self.frames,
            lead_frames=self.scenario.lead_frames,
            checks=checks,
        )
        if result["ok"] and (not complete or result.get("failed_checks")):
            raise SnapshotError("The game did not confirm the entire scenario and its checks.")
        if result["ok"] and not checks:
            result["status"] = "PLAYBACK_COMPLETE"
            result["message"] = "Input completed without gameplay assertions."
        if self.interval:
            if not math.isfinite(fps) or not 0 < fps <= 10000:
                raise SnapshotError("Missing or invalid game speed for motion capture.")
            result.update(capture_motion(root, directory, shots, self.frames, self.interval, fps))


def _observations(log: Path, frames: int, checks: int, recording: bool) -> tuple[float, bool, Scenario | None]:
    steps: list[Step] = []
    seen = 0
    lead_frames = 0
    fps = 0.0
    complete = False
    with log.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            if "[PLAY_DONE] " in line:
                complete = line.partition("[PLAY_DONE] ")[2].strip() == f"{frames} {checks}"
            if recording and "[PLAY_LEAD] " in line:
                lead_frames = int(line.partition("[PLAY_LEAD] ")[2])
            if "[PLAY_FPS] " in line:
                fps = float(line.partition("[PLAY_FPS] ")[2])
            if not recording or "[PLAY_INPUT] " not in line:
                continue
            try:
                row = json.loads(line.partition("[PLAY_INPUT] ")[2])
                seen += 1
                if row["frame"] != seen or seen > frames:
                    raise SnapshotError("Recording was interrupted or out of order.")
                step = Step(
                    frames=1,
                    held=row["keys"] + row["mouse"] + row["pad"],
                    mouse_x=row["mouse_x"],
                    mouse_y=row["mouse_y"],
                    axes=dict(zip(AXES, row["sticks"], strict=True)),
                )
            except (KeyError, TypeError, ValueError):
                raise SnapshotError("Invalid game control sample in the recording.") from None
            if steps and step == steps[-1].model_copy(update={"frames": 1}):
                steps[-1].frames += 1
            else:
                steps.append(step)
    if recording and (seen != frames or not complete):
        raise SnapshotError("Recording incomplete. Keep the game focused until recording finishes.")
    return fps, complete, Scenario(steps=steps, lead_frames=lead_frames) if recording else None


def capture_motion(root: Path, directory: Path, shots: list[Path], frames: int, interval: int, fps: float) -> dict:
    from PIL import Image

    indexed = {int(m[1]): shot for shot in shots if (m := re.search(r"motion(\d+)\.png$", shot.name))}
    expected = range(interval, frames + 1, interval)
    if set(indexed) != set(expected):
        raise SnapshotError(f"Expected motion frames {list(expected)}, collected {sorted(indexed)}.")
    ordered = [indexed[i] for i in expected]
    images = []
    try:
        for path in ordered:
            if path.is_symlink() or path.parent != directory / "shots":
                raise SnapshotError("Unexpected motion frame path.")
            with Image.open(path, formats=["PNG"]) as image:
                if image.width * image.height > 16_777_216:
                    raise SnapshotError("Motion frame exceeds 16 megapixels.")
                image.thumbnail((640, 360))
                images.append(image.convert("RGB"))
        dest = directory / "motion.webp"
        if dest.is_symlink():
            raise SnapshotError("Refusing a linked motion file.")
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            clip = Path(tmp) / "motion.webp"
            images[0].save(
                clip,
                format="WEBP",
                save_all=True,
                append_images=images[1:],
                duration=min(16777215, max(1, round(1000 * interval / fps))),
                loop=0,
            )
            clip.replace(dest)
        return dict(
            motion_file=dest.relative_to(root).as_posix(), captured_frames=len(images), playback_fps=fps / interval
        )
    finally:
        for image in images:
            image.close()


RUNTIME = r"""
global.__pt_before = global.__pt_now;
global.__pt_index = 0;
global.__pt_left = 0;
global.__pt_elapsed = 0;
global.__pt_checked = 0;

function __pt_key(_held, _code) {
    if (_code == vk_anykey) return array_length(_held) > 0;
    if (_code == vk_nokey) return array_length(_held) == 0;
    return array_contains(_held, _code);
}

function __pt_button(_held, _code) {
    if (_code == mb_any) return array_length(_held) > 0;
    if (_code == mb_none) return array_length(_held) == 0;
    return array_contains(_held, _code);
}

function __pt_codes(_names, _all, _codes) {
    var _out = [];
    for (var _i=0; _i<array_length(_names); ++_i) {
        array_push(_out, _codes[array_get_index(_all, _names[_i])]);
    }
    return _out;
}

function __pt_capture(_frame) {
    var _state = {frame:_frame, keys:[], mouse:[], pad:[], sticks:[], mouse_x:mouse_x, mouse_y:mouse_y};
    for (var _i=0; _i<global.__pt_key_count; ++_i) {
        if (keyboard_check(global.__pt_keys_codes[_i])) array_push(_state.keys,global.__pt_keys_names[_i]);
    }
    for (var _i=0; _i<array_length(global.__pt_mouse_codes); ++_i) {
        if (mouse_check_button(global.__pt_mouse_codes[_i])) array_push(_state.mouse,global.__pt_mouse_names[_i]);
    }
    var _connected = gamepad_is_connected(0);
    for (var _i=0; _i<array_length(global.__pt_pad_codes); ++_i) {
        if (_connected && gamepad_button_check(0,global.__pt_pad_codes[_i])) array_push(_state.pad,global.__pt_pad_names[_i]);
    }
    for (var _i=0; _i<4; ++_i) {
        array_push(_state.sticks,_connected ? gamepad_axis_value(0,global.__pt_axes[_i]) : 0);
    }
    show_debug_message("[PLAY_INPUT] " + json_stringify(_state));
    return _state;
}

function __pt_read(_c) {
    if (_c.object_name == "") {
        if (_c.variable == "room") return room_get_name(room);
        return variable_global_get(_c.variable);
    }
    var _skip = _c.index;
    for (var _i=0; _i<instance_count; ++_i) {
        var _inst = instance_id_get(_i);
        if (object_get_name(_inst.object_index) == _c.object_name) {
            if (_skip == 0) return variable_instance_get(_inst,_c.variable);
            _skip--;
        }
    }
    return undefined;
}

function __pt_check(_c, _frame) {
    var _v = __pt_read(_c), _e = _c.expected, _ok = false;
    var _scalar = is_string(_v) || is_numeric(_v) || is_bool(_v);
    if (_scalar && (is_string(_v) == is_string(_e))) {
        switch (_c.op) {
            case "==": _ok = _v == _e; break;
            case "!=": _ok = _v != _e; break;
            case ">": _ok = _v > _e; break;
            case "<": _ok = _v < _e; break;
            case ">=": _ok = _v >= _e; break;
            case "<=": _ok = _v <= _e; break;
        }
    }
    var _who = _c.object_name == "" ? "" : _c.object_name+"["+string(_c.index)+"].";
    var _actual = _scalar ? string_copy(string(_v),1,128) : typeof(_v);
    global.__pt_checked++;
    test_check(_ok,"frame "+string(_frame)+" "+_who+_c.variable+" "+_c.op+" "+string(_e)+" (got "+string_replace_all(string_replace_all(_actual,chr(10)," "),chr(13)," ")+")");
}

function agent_test_step(_frame) {
    var _n = global.__pt_elapsed;
    if (_n == 0) {
        // Runners may start behind other windows. No physical polling until focused.
        if (global.__pt_record) {
            if (!window_has_focus()) {
                if (_frame <= 300) return;
                test_check(false,"Recording requires a focused game window");
                test_end();
                return;
            }
            show_debug_message("[PLAY_LEAD] " + string(_frame-1));
        } else if (_frame <= global.__pt_lead) {
            return;
        }
        show_debug_message("[PLAY_FPS] " + string(game_get_speed(gamespeed_fps)));
    }
    if (_n > 0 && global.__pt_interval > 0) {
        if (_n mod global.__pt_interval == 0) test_shot("motion"+string(_n));
    }
    if (!global.__pt_record && _n>0 && global.__pt_left==0) {
        var _checks = global.__pt_steps[global.__pt_index-1].checks;
        for (var _i=0; _i<array_length(_checks); ++_i) __pt_check(_checks[_i],_n);
    }
    if (_n >= global.__pt_limit) {
        show_debug_message("[PLAY_DONE] "+string(_n)+" "+string(global.__pt_checked));
        test_end();
        return;
    }
    global.__pt_before = global.__pt_now;
    if (global.__pt_record || global.__pt_left == 0) {
        var _next;
        if (global.__pt_record) {
            if (!window_has_focus()) {
                test_check(false,"Recording stopped because game focus was lost");
                test_end();
                return;
            }
            _next = __pt_capture(_n+1);
        } else {
            _next = global.__pt_steps[global.__pt_index++];
            global.__pt_left = _next.frames;
        }
        _next.keys = __pt_codes(_next.keys,global.__pt_keys_names,global.__pt_keys_codes);
        _next.mouse = __pt_codes(_next.mouse,global.__pt_mouse_names,global.__pt_mouse_codes);
        _next.pad = __pt_codes(_next.pad,global.__pt_pad_names,global.__pt_pad_codes);
        global.__pt_now = _next;
    }
    global.__pt_left--;
    global.__pt_elapsed++;
}
"""
