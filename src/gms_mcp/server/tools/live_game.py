"""Talk to a running game: start an isolated build with the runtime bridge, send commands, take screenshots."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List

from gms_helpers.playtest import Check, Playtest, Step

from .. import background_runs
from ..mcp_types import Context
from ..project import _resolve_project_directory
from ..results import MAX_INLINE_IMAGE_BYTES, attach_result_image


def _failure(tool: str, exc: Exception) -> Dict[str, Any]:
    return {"ok": False, "tool": tool, "error": str(exc), "error_type": type(exc).__name__}


def _attach_screenshot(root: Path, result: Dict[str, Any]) -> None:
    """Return the saved image with the result, so the caller does not need a second read to look."""
    relative = result.get("screenshot") if result.get("ok") else None
    if not isinstance(relative, str):
        return
    image = root / relative
    try:
        if image.is_symlink() or not image.is_file():
            return
        size = image.stat().st_size
        if size > MAX_INLINE_IMAGE_BYTES:
            result["image_attached"] = False
            result["message"] = f"The image is {size} bytes, too large to attach. Open the image file to look at it."
            return
        attach_result_image(image.read_bytes())
    except OSError:
        return
    result["image_attached"] = True
    result["message"] = "The image is attached to this result and saved at `screenshot`."


def register(mcp: Any, ContextType: Any) -> None:
    globals()["Context"] = ContextType

    @mcp.tool()
    async def gm_game_start(
        label: str = "live",
        isolate_paths: List[str] | None = None,
        yyp_entries: List[str] | None = None,
        base_only: bool = False,
        ref: str = "HEAD",
        connect_timeout_seconds: int = 60,
        runtime_version: str | None = None,
        background: bool = False,
        debug: bool = False,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        Build a throwaway copy of the project, start the game and connect to it over the runtime bridge.

        debug=true installs the bridge and times Step/Draw events in the copy for gm_game_instances,
        gm_game_watch and gm_game_profile. No project edits are needed.
        At status RUNNING, drive it with gm_game_command ("ping", "help", "state", "console <line>",
        "log_tail 50"), gm_game_screenshot(name) and gm_game_log(lines), and end it with
        gm_game_stop(). RUNNING_NOT_CONNECTED: the game is up but has no bridge endpoint reading
        GMS_MCP_BRIDGE_PORT; BUILD_FAILED carries compiler errors. isolate_paths, yyp_entries,
        base_only and ref work as in gm_snapshot_compile. Needs a macOS host and the VM runtime.
        Takes minutes: after about 20 s it returns STILL_RUNNING and carries on; follow it with
        gm_build_status(label=...) until the game is up. background=true returns at once.
        """
        _ = ctx
        from gms_helpers import live_session

        from gms_helpers.snapshot_build import runs_directory, safe_label

        root = _resolve_project_directory(project_root)
        label = safe_label(label)  # the name the run is filed and reported under

        def work() -> Dict[str, Any]:
            return live_session.start(
                root,
                label=label,
                isolate_paths=isolate_paths,
                yyp_entries=yyp_entries,
                base_only=base_only,
                ref=ref,
                runtime_version=runtime_version,
                debug=debug,
                connect_timeout_seconds=float(connect_timeout_seconds),
            )

        try:
            run_dir = runs_directory(root, label)
            return await background_runs.run(
                run_dir, label, "gm_game_start", work, wait_seconds=background_runs.call_wait_seconds(root, background)
            )
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_game_start", exc)

    @mcp.tool()
    def gm_game_status(project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """Report whether the live game started by gm_game_start is running and connected, and what its endpoint supports."""
        _ = ctx
        from gms_helpers import live_session

        return live_session.status(_resolve_project_directory(project_root))

    @mcp.tool()
    async def gm_game_command(
        command: str, timeout_seconds: float = 5.0, project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Send one command line to the live game (from gm_game_start; a gm_run game takes gm_run_command) and return its answer.

        Every endpoint has: ping ("pong"), help (this game's commands, including any the project
        adds), state (room, game state, fps, instance count, ...), console <line> (a
        developer-console command and its output) and log_tail [count]. JSON answers come back
        parsed in `data`. Screenshots: gm_game_screenshot, which also collects the file.
        """
        _ = ctx
        from gms_helpers import live_session

        root = _resolve_project_directory(project_root)
        try:
            return await asyncio.to_thread(lambda: live_session.command(root, command, timeout_seconds))
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_game_command", exc)

    @mcp.tool()
    async def gm_game_screenshot(
        name: str = "shot", project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Take a screenshot of the live game started by gm_game_start and return the image.

        The image is attached to the result and saved inside .gms_mcp/runs/<label>/shots/ (`screenshot`).
        A very large image is saved only; `image_attached` says which happened.
        """
        _ = ctx
        from gms_helpers import live_session

        root = _resolve_project_directory(project_root)
        try:
            result = await asyncio.to_thread(lambda: live_session.screenshot(root, name))
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_game_screenshot", exc)
        _attach_screenshot(root, result)
        return result

    @mcp.tool()
    def gm_game_log(
        lines: int = 100, pattern: str = "", project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Read the live game's log file: every show_debug_message line and runtime error, not only bridge logs.

        pattern is an optional regular expression that keeps only matching lines.
        """
        _ = ctx
        from gms_helpers import live_session

        try:
            return live_session.game_log(_resolve_project_directory(project_root), lines, pattern or None)
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_game_log", exc)

    @mcp.tool()
    async def gm_game_stop(project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """Stop the live game, release this project's runtime lease, and return where its log and screenshots were saved."""
        _ = ctx
        from gms_helpers import live_session

        root = _resolve_project_directory(project_root)
        try:
            return await asyncio.to_thread(lambda: live_session.stop(root))
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_game_stop", exc)

    @mcp.tool()
    async def gm_game_instances(
        object_name: str = "",
        instance_id: int | None = None,
        offset: int = 0,
        limit: int = 50,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """List active instances by exact object name or ID in a connected game. Page with next_offset (limit 1–100).
        Pass a single ID to see up to 256 variable names. Use the returned ID with gm_game_watch."""
        from gms_helpers import live_debug

        return await asyncio.to_thread(
            live_debug.observe,
            live_debug.instances,
            _resolve_project_directory(project_root),
            object_name,
            instance_id,
            offset,
            limit,
        )

    @mcp.tool()
    async def gm_game_watch(
        variables: List[str],
        instance_id: int | None = None,
        samples: int = 5,
        interval_frames: int = 1,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Sample 1–8 named globals (omit global.) or variables on an instance from gm_game_instances.
        Returns 1–60 samples over up to 300 game frames. Strings stop at 128 characters, complex values
        report only their type. Request only needed variables. Do not request secrets or expressions."""
        from gms_helpers import live_debug

        return await asyncio.to_thread(
            live_debug.observe,
            live_debug.watch,
            _resolve_project_directory(project_root),
            variables,
            instance_id,
            samples,
            interval_frames,
        )

    @mcp.tool()
    async def gm_game_profile(
        frames: int = 60,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Measure 1–300 frame intervals against the target FPS. gm_game_start(debug=true) also ranks
        the 20 costliest Step/Draw events by total elapsed time for normally completed calls. Includes
        nested work and instrumentation overhead. Does not measure GPU time."""
        from gms_helpers import live_debug

        return await asyncio.to_thread(
            live_debug.observe, live_debug.profile, _resolve_project_directory(project_root), frames
        )

    @mcp.tool()
    async def gm_playtest(
        steps: List[Step] | None = None,
        replay_label: str = "",
        record_frames: int = 0,
        final_checks: List[Check] | None = None,
        capture_every: int = 0,
        label: str = "playtest",
        runtime_version: str | None = None,
        timeout_seconds: int = 120,
        background: bool = False,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Run a gameplay scenario in a new macOS VM snapshot. No running bridge needed.
        Choose one: steps (hold controls for frames, then check globals, room or instance fields),
        replay_label (rerun a saved scenario against current code), or record_frames (explicitly
        capture focused game controls, mouse and gamepad 0 for later replay). Up to 600 frames.
        Add final_checks on replay to verify a recorded run.
        Each step replaces all input. Supports GML polling during Step, not OS input or key events.
        capture_every=N saves up to 60 screenshots and a WebP clip. Use a unique label to keep a run.
        TEST_PASSED requires checks. PLAYBACK_COMPLETE means no assertions. Follow STILL_RUNNING
        with gm_build_status(label=...). Use gm_build_stop to cancel.
        """
        from gms_helpers.snapshot_build import run_test, runs_directory, safe_label

        root = _resolve_project_directory(project_root)
        label = safe_label(label)
        try:
            plan = Playtest(root, steps, replay_label, record_frames, capture_every, final_checks)
            if not 1 <= timeout_seconds <= 3600:
                raise ValueError("Use a timeout of 1–3600 seconds.")

            def work() -> Dict[str, Any]:
                return run_test(
                    root, playtest=plan, label=label, runtime_version=runtime_version, timeout_seconds=timeout_seconds
                )

            return await background_runs.run(
                runs_directory(root, label),
                label,
                "gm_playtest",
                work,
                wait_seconds=background_runs.call_wait_seconds(root, background),
            )
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_playtest", exc)
