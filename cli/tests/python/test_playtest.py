"""Scenario validation, replay evidence, snapshot isolation and motion capture."""

import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image

from gms_helpers import playtest as pt
from gms_helpers.snapshot_build import SnapshotError, runs_directory
from gms_helpers.synthetic_project import create_synthetic_project


@pytest.mark.parametrize(
    "bad",
    [
        {"frames": 0},
        {"frames": 1, "held": ["A", "A"]},
        {"frames": 1, "held": ["vk_right); exit;"]},
        {"frames": 1, "axes": {"gp_axislh": 1.1}},
        {"frames": 1, "axes": {"foo": 0.1}},
        {"frames": 1, "mouse_x": float("nan")},
        {"frames": 1, "extra": 1},
    ],
)
def test_step_rejects_bad_controls(bad):
    with pytest.raises(ValueError):
        pt.Step.model_validate(bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"variable": "x+1", "expected": 0},
        {"variable": "__pt_now", "expected": True},
        {"variable": "name", "expected": "line\nbreak"},
        {"variable": "x", "expected": 2**53},
        {"variable": "name", "op": ">", "expected": "x"},
        {"variable": "x", "index": 1, "expected": 3},
    ],
)
def test_check_is_data_only(bad):
    with pytest.raises(ValueError):
        pt.Check.model_validate(bad)


def test_bounds_and_exclusive_modes(tmp_path):
    with pytest.raises(ValueError, match="exactly one"):
        pt.Playtest(tmp_path, None, "", 0, 0)
    with pytest.raises(ValueError, match="exactly one"):
        pt.Playtest(tmp_path, [pt.Step(frames=1)], "old", 0, 0)
    with pytest.raises(ValueError, match="Record"):
        pt.Playtest(tmp_path, None, "", 601, 0)
    with pytest.raises(ValueError, match="600 frames"):
        pt.Playtest(tmp_path, [pt.Step(frames=301)] * 2, "", 0, 0)
    with pytest.raises(ValueError, match="screenshots"):
        pt.Playtest(tmp_path, None, "", 61, 1)
    with pytest.raises(ValueError, match="replaying"):
        pt.Playtest(tmp_path, None, "", 6, 1, [pt.Check(variable="room", expected="r")])
    assert pt.Playtest(tmp_path, None, "", 600, 10).frames == 600


def test_rewrite_only_polling_sites_in_snapshot(tmp_path):
    path = tmp_path / "objects/o_player/Step_0.gml"
    path.parent.mkdir(parents=True)
    untouched = """// keyboard_check(vk_up)
var _s = "mouse_x"; /* gamepad_axis_value(0,0) */
var _obj = {mouse_x: 2}; _obj.mouse_x++; obj.keyboard_check(4);
"""
    path.write_text(
        untouched
        + """if (keyboard_check_pressed /*hi*/ (vk_right)) x = mouse_x;
if (device_mouse_check_button(0, mb_left)) y = device_mouse_y(0);
speed = gamepad_axis_value(0,gp_axislh);"""
    )
    with pytest.raises(SnapshotError, match="isolated"):
        pt.redirect_inputs(tmp_path)
    (tmp_path / ".gms-mcp-snapshot").touch()
    assert pt.redirect_inputs(tmp_path) == 5
    body = path.read_text()
    assert body.startswith(untouched)
    assert "__pt_keyboard_check_pressed /*hi*/ (vk_right)" in body and "global.__pt_now.mouse_x" in body
    assert "__pt_device_mouse_check_button" in body and "__pt_gamepad_axis_value" in body
    with pytest.raises(SnapshotError, match="Reserved"):
        pt.redirect_inputs(tmp_path)


def test_scripted_failure_saves_replay_without_evaluating_expected_values(tmp_path):
    directory = runs_directory(tmp_path, "demo")
    directory.mkdir(parents=True)
    check = pt.Check(variable="title", expected="O'Neill")
    plan = pt.Playtest(
        tmp_path,
        [pt.Step(frames=3, held=["A", "mb_left", "gp_face1"], axes={"gp_axislh": 0.5}, checks=[check])],
        "",
        0,
        0,
    )
    assert "O'Neill" not in plan.code() and r"O\u0027Neill" in plan.code()
    result = {"ok": False, "status": "TEST_FAILED"}
    log = directory / "run.log"
    log.write_text("[PLAY_DONE] 3 1\n[TEST_RESULT] FAIL failures=1")
    plan.finish(tmp_path, directory, result, [], log)
    assert result["status"] == "TEST_FAILED"
    rerun = pt.Playtest(tmp_path, None, "demo", 0, 0)
    assert rerun.code() == plan.code()
    assert "keyboard_check_direct" in rerun.code()
    assert pt.load_scenario(tmp_path, "demo").steps[0].checks[0].expected == "O'Neill"
    log.write_text("[PLAY_DONE] 3 0")
    with pytest.raises(SnapshotError, match="confirm"):
        plan.finish(tmp_path, directory, {"ok": True}, [], log)


def sample(frame, keys):
    return (
        "[PLAY_INPUT] "
        + json.dumps(
            dict(
                frame=frame, keys=keys, mouse=["mb_left"], pad=["gp_face1"], mouse_x=5, mouse_y=8, sticks=[0.5, 0, 0, 0]
            )
        )
        + "\n"
    )


def test_recording_coalesces_equal_frames_and_can_add_checks_on_replay(tmp_path):
    directory = runs_directory(tmp_path, "take")
    directory.mkdir(parents=True)
    log = directory / "run.log"
    log.write_text(
        "[PLAY_LEAD] 10\n" + sample(1, ["vk_right"]) + sample(2, ["vk_right"]) + sample(3, []) + "[PLAY_DONE] 3 0"
    )
    result = {"ok": True}
    pt.Playtest(tmp_path, None, "", 3, 0).finish(tmp_path, directory, result, [], log)
    assert result["status"] == "PLAYBACK_COMPLETE"
    check = pt.Check(variable="x", object_name="o_player", op=">", expected=0)
    rerun = pt.Playtest(tmp_path, None, "take", 0, 0, [check])
    assert rerun.scenario.lead_frames == 10
    first, last = rerun.scenario.steps
    assert (first.frames, last.frames) == (2, 1) and last.checks == [check]
    assert first.held == ["vk_right", "mb_left", "gp_face1"] and first.axes["gp_axislh"] == 0.5
    assert not pt.load_scenario(tmp_path, "take").steps[-1].checks


@pytest.mark.parametrize("text", ["", sample(2, []), "[PLAY_INPUT] {}", sample(1, []) + "[PLAY_DONE] 1 1"])
def test_incomplete_recording_never_replaces_saved_take(tmp_path, text):
    log = tmp_path / "run.log"
    log.write_text(text)
    dest = tmp_path / "scenario.json"
    dest.write_text("keep")
    with pytest.raises(SnapshotError):
        pt.Playtest(tmp_path, None, "", 1, 0).finish(tmp_path, tmp_path, {"ok": True}, [], log)
    assert dest.read_text() == "keep"


def test_invalid_or_linked_scenarios(tmp_path):
    with pytest.raises(ValueError, match="exact label"):
        pt.load_scenario(tmp_path, "../external")
    dest = runs_directory(tmp_path, "demo") / "scenario.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"steps":[{"frames":1,"held":["untrusted()"]}]}')
    with pytest.raises(ValueError, match="Invalid saved"):
        pt.load_scenario(tmp_path, "demo")
    link = runs_directory(tmp_path, "link") / "scenario.json"
    link.parent.mkdir()
    link.symlink_to(dest)
    with pytest.raises(ValueError, match="safe scenario"):
        pt.load_scenario(tmp_path, "link")


def test_clip_uses_frame_order_and_game_speed(tmp_path):
    directory = runs_directory(tmp_path, "move")
    (directory / "shots").mkdir(parents=True)
    shots = []
    for n, colour in [(10, "blue"), (5, "red")]:
        shot = directory / "shots" / f"__agent_shot_motion{n}.png"
        Image.new("RGB", (800, 400), colour).save(shot)
        shots.append(shot)
    result = {"ok": True}
    log = directory / "run.log"
    log.write_text("[PLAY_FPS] 30\n[PLAY_DONE] 10 0\n")
    plan = pt.Playtest(tmp_path, [pt.Step(frames=10)], "", 0, 5)
    plan.finish(tmp_path, directory, result, shots, log)
    assert result["captured_frames"] == 2 and result["playback_fps"] == 6
    with Image.open(tmp_path / result["motion_file"]) as clip:
        assert clip.n_frames == 2 and clip.size == (640, 320)
        assert clip.getpixel((2, 2))[0] > 245
        clip.seek(1)
        assert clip.getpixel((2, 2))[2] > 245
    with pytest.raises(SnapshotError, match="Expected motion"):
        plan.finish(tmp_path, directory, result, shots[:1], log)
    with pytest.raises(SnapshotError, match="Unexpected motion"):
        pt.capture_motion(tmp_path, directory, [tmp_path / "motion5.png"], 5, 5, 60)


def test_public_tool_background_and_validation(tmp_path: Path, monkeypatch):
    from gms_mcp.gamemaker_mcp_server import build_server
    from gms_mcp.server.results import unwrap_call_tool_result
    from gms_helpers import snapshot_build
    from gms_mcp.server import background_runs

    root = tmp_path / "game"
    create_synthetic_project(root, project_name="demo", ide_version="2024.14.3.217")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "bridge")
    calls = []

    def run(project, **options):
        assert project == root.resolve()
        calls.append(options)
        return {"ok": True, "status": "TEST_PASSED", "checks": 1}

    async def runner(path, label, op, work, wait_seconds):
        assert wait_seconds == 0
        return {**work(), "label": label, "operation": op}

    monkeypatch.setattr(snapshot_build, "run_test", run)
    monkeypatch.setattr(background_runs, "run", runner)
    server = build_server()

    def call(**args):
        return unwrap_call_tool_result(asyncio.run(server.call_tool("gm_playtest", args)))

    assert not call()["ok"]
    args = dict(
        steps=[dict(frames=12, held=["vk_right"], checks=[dict(variable="room", expected="demo")])], background=True
    )
    assert not call(**args, timeout_seconds=-1)["ok"]
    assert call(**args)["checks"] == 1 and len(calls) == 1
    assert calls[0]["playtest"].frames == 12
