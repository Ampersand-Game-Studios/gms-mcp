"""A running game an agent can talk to: isolated snapshot + runtime bridge.

``start`` compiles a snapshot, launches it with the bridge port in its environment and
waits for the game's endpoint to connect. ``command`` then sends bridge commands;
``stop`` ends the game and files its log and screenshots under ``.gms_mcp/runs/<label>/``.

Runtime bridge contract (protocol 2), shared by every game-side endpoint:

* Transport: TCP on 127.0.0.1. The MCP server listens; the game connects out to the port
  named in the ``GMS_MCP_BRIDGE_PORT`` environment variable. A game started without that
  variable must not open a socket at all. The non-empty ``GMS_MCP_BRIDGE_TOKEN``
  is required too; include it as ``token`` in the first HELLO JSON message.
* Framing: UTF-8 lines ending in ``\\n``. NUL bytes are ignored.
* Game -> server: ``HELLO:<json>`` once after connecting, ``LOG:<ms>|<text>``,
  ``RSP:<id>|<result>``.
* Server -> game: ``CMD:<id>|<name> <arguments>``.
* A result is plain text, or one line of JSON when it starts with ``{`` or ``[``.
  A failure is ``ERR:<code> <message>``.
* Standard commands every endpoint provides: ``ping`` (-> ``pong``), ``help``, ``state``,
  ``screenshot [name]``, ``log_tail [count]``, ``console <command line>``.
  ``input ...`` is reserved for input injection by a test harness.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import run_status, snapshot_build
from .runner_output import is_runner_line
from .agent_locks import DirectoryLock
from .mac_runtime import prepare_mac_runtime, project_identity, project_run_lock
from .bridge_server import BridgeServer
from .bounded_regex import RegexTimeoutError, search_many
from .project_config import project_setting
from .run_session import RunSessionManager

BRIDGE_PORT_ENVIRONMENT_VARIABLE = "GMS_MCP_BRIDGE_PORT"
BRIDGE_TOKEN_ENVIRONMENT_VARIABLE = "GMS_MCP_BRIDGE_TOKEN"
STANDARD_COMMANDS = ("ping", "help", "state", "screenshot", "log_tail", "console")
BRIDGE_PROTOCOL = 2
# Protocol 3 keeps the framing of 2 and only adds command words, so both can be driven.
SUPPORTED_BRIDGE_PROTOCOLS = (BRIDGE_PROTOCOL, 3)


class LiveSessionError(snapshot_build.SnapshotError):
    """A live session request cannot be served; the message says what to do next."""


@dataclass
class LiveSession:
    project_root: Path
    label: str
    process: subprocess.Popen
    bridge: BridgeServer
    lock: DirectoryLock
    label_lock: DirectoryLock
    save_dir: Path
    staging: Path
    debug_log: Path
    run_dir: Path
    work_dir: Path
    started_wall: float = field(default_factory=time.time)
    screenshot_prefix: str = "__agent_shot_"
    run_id: str | None = None
    cleaned: bool = False
    cleanup_guard: threading.Lock = field(default_factory=threading.Lock)

    @property
    def alive(self) -> bool:
        return self.process.poll() is None


_SESSIONS: dict[str, LiveSession] = {}
_SESSIONS_GUARD = threading.Lock()


def _key(project_root: str | Path) -> str:
    return str(Path(project_root).resolve())


def get_session(project_root: str | Path) -> LiveSession | None:
    with _SESSIONS_GUARD:
        return _SESSIONS.get(_key(project_root))


def _require_session(project_root: str | Path) -> LiveSession:
    session = get_session(project_root)
    if session is None:
        raise LiveSessionError(_no_live_game_message(project_root))
    return session


def _no_live_game_message(project_root: str | Path) -> str:
    """Say which tools reach the game that is running, since gm_run games are not live sessions."""
    run = RunSessionManager(Path(project_root)).get_current_session()
    if run is not None and not run.isolated_runtime:
        return (
            "This project's game was started with gm_run, and gm_game_command, gm_game_screenshot "
            "and gm_game_log only reach a game started with gm_game_start. Send commands to it with "
            "gm_run_command and read its __mcp_log lines with gm_run_logs."
        )
    if sys.platform != "darwin":
        return (
            "No live game is running for this project. gm_game_start, which these tools need, runs on macOS "
            "hosts only. On this host start the game with gm_run and use gm_run_command and gm_run_logs; "
            "gm_bridge_enable_one_shot installs the bridge they talk to."
        )
    return "No live game is running for this project. Start one with gm_game_start."


def endpoint_problem(hello: dict[str, Any] | None) -> str | None:
    """Why a connected endpoint cannot be driven by this server, or None."""
    protocol = (hello or {}).get("protocol")
    if isinstance(protocol, bool) or protocol not in SUPPORTED_BRIDGE_PROTOCOLS:
        return (
            f"The game's bridge endpoint speaks protocol {protocol!r}, but this server needs protocol "
            f"{' or '.join(map(str, SUPPORTED_BRIDGE_PROTOCOLS))}. Reinstall the bridge with gm_bridge_install (or update the project's endpoint), "
            "then restart the game."
        )
    return None


def unsupported_command(hello: dict[str, Any] | None, text: str) -> dict[str, Any] | None:
    """A clear refusal when the endpoint's HELLO lists its commands and ``text`` is not one of them."""
    commands = (hello or {}).get("commands")
    if not isinstance(commands, list) or not all(isinstance(name, str) for name in commands):
        return None
    name = text.strip().split(" ", 1)[0]
    if name in commands:
        return None
    return {
        "ok": False,
        "command": text,
        "error_code": "unsupported",
        "error": f"The game's bridge endpoint does not provide '{name}'.",
        "supported_commands": commands,
    }


def parse_bridge_result(text: str | None) -> dict[str, Any]:
    """Interpret one bridge response line."""
    raw = "" if text is None else str(text)
    if raw.startswith("ERR:"):
        code, _, message = raw[4:].partition(" ")
        return {"ok": False, "error_code": code or "error", "error": message or raw[4:], "result": raw}
    if raw[:1] in "{[":
        try:
            return {"ok": True, "result": raw, "data": json.loads(raw)}
        except ValueError:
            pass
    return {"ok": True, "result": raw}


_BRIDGE_LAUNCH_ENVIRONMENT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "bridge_launch_environment", default=None
)


@contextlib.contextmanager
def bridge_launch_environment(environment: dict[str, str]):
    """Use a listener owned by the calling MCP process instead of the disposable launch worker."""
    reset_handle = _BRIDGE_LAUNCH_ENVIRONMENT.set(environment)
    try:
        yield
    finally:
        _BRIDGE_LAUNCH_ENVIRONMENT.reset(reset_handle)


def _write_run_meta(run_dir: Path, *, label: str, run_id: str | None, pid: int | None = None) -> None:
    """Persist run_id -> label metadata beside run.log so gm_run_log can resolve a run_id."""
    if not run_id:
        return
    run_status.ensure_state_directory(run_dir)
    meta_path = run_dir / "run_meta.json"
    if meta_path.is_symlink():
        return
    payload: dict[str, Any] = {"label": label, "run_id": run_id}
    if pid is not None:
        payload["pid"] = pid
    meta_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _archive_run_log(
    run_dir: Path,
    source_log: Path | None,
    *,
    label: str,
    run_id: str | None,
    pid: int | None = None,
) -> Path | None:
    """Archive ``source_log`` alongside ``run_meta.json``, or clear stale archive files if absent."""
    destination = run_dir / "run.log"
    meta_path = run_dir / "run_meta.json"
    if (source_log is not None and source_log.is_symlink()) or destination.is_symlink() or meta_path.is_symlink():
        raise LiveSessionError("Refusing to archive a run-log symlink.")
    if source_log is not None and source_log.is_file():
        snapshot_build.copy_artifact(source_log, destination)
        _write_run_meta(run_dir, label=label, run_id=run_id, pid=pid)
        return destination
    destination.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)
    return None


def _launch_game(runner: Path, staging: Path, game_file: Path, run_dir: Path, environment: dict[str, str]):
    """Launch with explicit session credentials, removing any inherited bridge settings."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in (BRIDGE_PORT_ENVIRONMENT_VARIABLE, BRIDGE_TOKEN_ENVIRONMENT_VARIABLE)
    }
    env.update(environment)
    env["GMS_MUTE"] = "1"
    run_status.ensure_state_directory(run_dir)
    with snapshot_build.artifact_writer(run_dir / "runner_stderr.log") as stderr_log:
        process = subprocess.Popen(
            [
                str(runner),
                "-game",
                snapshot_build.mac_game_path(game_file),
                "-debugoutput",
                "debug.txt",
                "-output",
                "debug.txt",
            ],
            cwd=str(staging),
            stdout=stderr_log,
            stderr=subprocess.STDOUT,
            env=env,
        )
    return process, staging / "debug.txt"


def _start(
    project_root: str | Path,
    *,
    label: str = "live",
    isolate_paths: Iterable[str] | None = None,
    yyp_entries: Iterable[str] | None = None,
    base_only: bool = False,
    ref: str = "HEAD",
    runtime: str = "VM",
    runtime_version: str | None = None,
    attempts: int | None = None,
    connect_timeout_seconds: float = 60.0,
    debug: bool = False,
    test_code: str | None = None,
    lock_timeout_seconds: float = 3600.0,
    lock: DirectoryLock,
    label_lock: DirectoryLock,
) -> dict[str, Any]:
    root = Path(project_root).resolve()
    existing = get_session(root)
    if existing is not None:
        if existing.alive:
            raise LiveSessionError(
                f"A live game ('{existing.label}') is already running for this project. Use it, or stop it "
                "with gm_game_stop before starting another."
            )
        # start() already reconciled any predecessor while holding the new leases.
        _forget_session(existing)

    public, build, work, tools = snapshot_build.snapshot_compile(
        root,
        label=label,
        isolate_paths=isolate_paths,
        yyp_entries=yyp_entries,
        ref=ref,
        base_only=base_only,
        runtime=runtime,
        runtime_version=runtime_version,
        attempts=attempts,
        test_code=test_code,
        keep_work_dir=True,
        debug=debug,
    )
    if not build.ok or build.game_archive is None:
        shutil.rmtree(work, ignore_errors=True)
        public["connected"] = False
        return public

    run_dir = snapshot_build.runs_directory(root, label)
    screenshot_prefix = str(project_setting(root, "test.screenshot_prefix", "__agent_shot_"))
    bridge = BridgeServer(port=0)
    process: subprocess.Popen | None = None
    staging: Path | None = None
    try:
        runner = snapshot_build.require_mac_runner(tools)
        launch_environment = _BRIDGE_LAUNCH_ENVIRONMENT.get()
        owns_bridge = launch_environment is None
        if launch_environment is None:
            bridge_enabled = bridge.start()
            launch_environment = (
                {BRIDGE_PORT_ENVIRONMENT_VARIABLE: str(bridge.port), BRIDGE_TOKEN_ENVIRONMENT_VARIABLE: bridge.token}
                if bridge_enabled
                else {}
            )
        else:
            bridge_enabled = bool(launch_environment)
        bridge_port = int(launch_environment[BRIDGE_PORT_ENVIRONMENT_VARIABLE]) if bridge_enabled else None
        owned_runtime = prepare_mac_runtime(runner, root, label)
        staging = owned_runtime.staging
        staging, game_file = snapshot_build.stage_game_archive(build.game_archive, staging)
        snapshot_build.clear_stale_screenshots(screenshot_prefix, owned_runtime.save_dir)
        shots = run_dir / "shots"
        if shots.exists():
            shutil.rmtree(shots)
        run_status.raise_if_stopped()
        run_status.report_stage("starting the game")
        process, debug_log = _launch_game(
            owned_runtime.runner,
            staging,
            game_file,
            run_dir,
            launch_environment,
        )
        lock.bind_process(process.pid)
        label_lock.bind_process(process.pid)
        run_status.report_stage("connecting to the game", live_log=str(debug_log))
        deadline = time.monotonic() + connect_timeout_seconds
        while (
            owns_bridge
            and bridge_enabled
            and time.monotonic() < deadline
            and not bridge.is_connected
            and process.poll() is None
        ):
            run_status.raise_if_stopped()
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        # Give the endpoint a moment to send its handshake.
        handshake_deadline = time.monotonic() + 2.0
        while owns_bridge and bridge.is_connected and bridge.hello is None and time.monotonic() < handshake_deadline:
            time.sleep(0.05)
        # Last chance to honour a stop: past here the game is handed over as running.
        run_status.raise_if_stopped()
    except BaseException:
        snapshot_build.stop_process(process)
        bridge.stop()
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        lock.release()
        shutil.rmtree(work, ignore_errors=True)
        raise

    session = LiveSession(
        project_root=root,
        label=public["label"],
        process=process,
        bridge=bridge,
        lock=lock,
        label_lock=label_lock,
        save_dir=owned_runtime.save_dir,
        staging=staging,
        debug_log=debug_log,
        run_dir=run_dir,
        work_dir=work,
        screenshot_prefix=screenshot_prefix,
    )
    try:
        from .runner import GameMakerRunner

        identity = GameMakerRunner(root)._snapshot_macos_processes().get(process.pid)
        if identity is None and process.poll() is None:
            raise LiveSessionError("Cannot persist the owned runner identity; stopping this launch safely.")
        persisted = RunSessionManager(root).create_session(
            pid=process.pid,
            exe_path=str(game_file),
            platform_target="macOS",
            runtime_type=runtime,
            log_file=str(debug_log),
            bridge_port=bridge_port,
            isolated_runtime=True,
            runtime_label=session.label,
            runtime_work_dir=str(work),
            runtime_work_root=str(snapshot_build._work_root().resolve()),
            runtime_save_dir=str(owned_runtime.save_dir),
            macos_runner_commands={str(process.pid): identity.command} if identity else {},
            macos_runner_starts={str(process.pid): identity.started} if identity else {},
        )
        session.run_id = persisted.run_id
    except BaseException:
        snapshot_build.stop_process(process)
        _cleanup(session)
        raise
    with _SESSIONS_GUARD:
        _SESSIONS[_key(root)] = session
    threading.Thread(target=_watch_exit, args=(session,), daemon=True, name=f"gms-game-{process.pid}").start()

    public["pid"] = process.pid
    public["run_id"] = session.run_id
    public["save_directory"] = str(owned_runtime.save_dir)
    public["bundle_id"] = owned_runtime.bundle_id
    public["connected"] = bridge.is_connected
    public["bridge_port"] = bridge_port
    public["bridge_enabled"] = bridge_enabled
    if not bridge_enabled:
        public["bridge_error"] = (
            "Could not bind a local bridge socket; game launched without bridge credentials."
            if owns_bridge
            else "Bridge disabled by the launching MCP server; game launched without bridge credentials."
        )
    public["endpoint"] = bridge.hello
    public["running"] = session.alive
    if not session.alive:
        public["exit_code"] = session.process.poll()
        public["ok"] = False
        public["status"] = "GAME_EXITED"
        public["message"] = (
            "The game exited during start-up. The log tail shows why (a runtime error in a Create event is "
            "the usual cause)."
        )
        # Stop first: it waits for any exit cleanup already under way, which archives the log and
        # deletes the staging folder, so the tail is read from wherever the log now lives.
        stop(root)
        public["log_tail"] = snapshot_build.tail_lines(session.debug_log, 40, omit=is_runner_line)
    elif not bridge_enabled:
        public["status"] = "RUNNING_WITHOUT_BRIDGE"
        public["message"] = public["bridge_error"]
    elif not owns_bridge:
        public["status"] = "RUNNING"
        public["message"] = "The game is running; the launching MCP server owns its bridge connection."
    elif bridge.is_connected and (problem := endpoint_problem(bridge.hello)):
        public["status"] = "RUNNING_UNSUPPORTED_ENDPOINT"
        public["message"] = problem
    elif not bridge.is_connected:
        public["status"] = "RUNNING_NOT_CONNECTED"
        public["message"] = (
            "The game is running but its bridge endpoint did not connect within "
            f"{int(connect_timeout_seconds)}s. gm_game_log still works. The project needs a bridge endpoint "
            f"that reads the {BRIDGE_PORT_ENVIRONMENT_VARIABLE} environment variable and is enabled in this "
            "build (see documentation/BRIDGE.md, 'Runtime bridge protocol 2')."
        )
        if bridge.missing_credential_seen:
            public["message"] = (
                "The game is running and its bridge endpoint connected, but its HELLO carried no session "
                f"credential, so it was refused. Update the project's endpoint to send `token` read from the "
                f"{BRIDGE_TOKEN_ENVIRONMENT_VARIABLE} environment variable (see documentation/BRIDGE.md, "
                "'Runtime bridge protocol 2'). gm_game_log still works."
            )
    else:
        public["status"] = "RUNNING"
        public["message"] = (
            "Game running and connected. Use gm_game_command (ping, help, state, console <line>, "
            "log_tail [n]), gm_game_screenshot and gm_game_log; call gm_game_stop when finished to "
            "release this project session."
        )
        if debug:
            public["message"] = (
                "Inspect with gm_game_instances, sample variables with gm_game_watch and time Step/Draw "
                "events with gm_game_profile. Use gm_game_stop when finished."
            )
    return public


def status(project_root: str | Path) -> dict[str, Any]:
    session = get_session(project_root)
    if session is None:
        persisted = RunSessionManager(Path(project_root)).get_current_session()
        if persisted is not None and persisted.isolated_runtime:
            from .runner import GameMakerRunner

            runner = GameMakerRunner(Path(project_root))
            processes = runner._snapshot_macos_processes()
            owned, _ = runner._tracked_macos_helper_pids(persisted, processes)
            if not owned:
                stop_persisted(project_root, persisted)
            return {
                "ok": True,
                "running": bool(owned),
                "connected": False,
                "pid": persisted.pid,
                "label": persisted.runtime_label,
                "save_directory": persisted.runtime_save_dir,
                "message": "Bridge control belongs to the server that launched this session.",
            }
        return {
            "ok": True,
            "running": False,
            "connected": False,
            "message": "No live game. Start one with gm_game_start.",
        }
    if not session.alive:
        _cleanup(session)
    return {
        "ok": True,
        "running": session.alive,
        "connected": session.bridge.is_connected,
        "label": session.label,
        "bridge_port": session.bridge.port,
        "endpoint": session.bridge.hello,
        "uptime_seconds": round(time.time() - session.started_wall, 1),
        "exit_code": session.process.poll(),
        "pid": session.process.pid,
        "save_directory": str(session.save_dir),
    }


def command(project_root: str | Path, text: str, timeout_seconds: float = 5.0) -> dict[str, Any]:
    session = _require_session(project_root)
    if not session.alive:
        raise LiveSessionError(
            "The live game has exited. Read why with gm_game_log, then gm_game_stop and gm_game_start again."
        )
    if not session.bridge.is_connected:
        raise LiveSessionError(
            "The game is running but its bridge endpoint is not connected, so it cannot receive commands. "
            "gm_game_log shows the game log; see gm_game_start's message for what the project needs."
        )
    if "\n" in text or "\r" in text:
        raise LiveSessionError("A bridge command is a single line; remove the line breaks.")
    problem = endpoint_problem(session.bridge.hello)
    if problem:
        raise LiveSessionError(problem)
    refusal = unsupported_command(session.bridge.hello, text)
    if refusal is not None:
        return refusal
    result = session.bridge.send_command(text, timeout=timeout_seconds)
    if not result.success:
        return {
            "ok": False,
            "command": text,
            "error": result.error or "The game did not answer.",
            "hint": "A timeout usually means the game is paused in a debugger, frozen, or the command is "
            "unknown to an old endpoint. Try `ping`, then `help` to list supported commands.",
        }
    parsed = parse_bridge_result(result.result)
    parsed["command"] = text
    return parsed


def screenshot(project_root: str | Path, name: str = "shot", timeout_seconds: float = 10.0) -> dict[str, Any]:
    session = _require_session(project_root)
    safe = snapshot_build.safe_label(name)
    answer = command(project_root, f"screenshot {safe}", timeout_seconds)
    if not answer.get("ok"):
        return answer
    raw_data = answer.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    source = Path(str(data.get("file", ""))) if data.get("file") else None
    if source is not None and (
        source.is_symlink() or source.resolve().parent != session.save_dir.resolve() or source.suffix.lower() != ".png"
    ):
        return {"ok": False, "error": "The screenshot path is outside this session's save directory."}
    shots_dir = session.run_dir / "shots"
    if shots_dir.is_symlink():
        raise LiveSessionError("The screenshot destination must not be a symlink.")
    run_status.ensure_state_directory(shots_dir)
    deadline = time.monotonic() + timeout_seconds
    # screen_save writes at the end of the frame; wait for a complete file.
    while source is not None and time.monotonic() < deadline:
        if source.is_file() and source.stat().st_size > 0:
            break
        time.sleep(0.1)
    if source is None or not source.is_file():
        return {
            "ok": False,
            "command": answer["command"],
            "error": "The game accepted the screenshot command but no image file appeared.",
            "hint": 'The endpoint must answer with JSON {"file": "<absolute path>"} after calling screen_save.',
        }
    target = shots_dir / f"{safe}.png"
    if source.is_symlink() or source.resolve().parent != session.save_dir.resolve() or target.is_symlink():
        raise LiveSessionError("Screenshot paths changed or contain a symlink; preserving the files.")
    shutil.move(str(source), str(target))
    return {
        "ok": True,
        "screenshot": snapshot_build._relative(session.project_root, target),
        "message": "Open the image file to look at it.",
    }


def game_log(project_root: str | Path, lines: int = 100, pattern: str | None = None) -> dict[str, Any]:
    session = _require_session(project_root)
    content = (
        session.debug_log.read_text(encoding="utf-8", errors="replace").splitlines()
        if session.debug_log.is_file()
        else []
    )
    if pattern:
        try:
            matches = search_many(pattern, content)
        except RegexTimeoutError as exc:
            raise LiveSessionError(f"pattern matching timed out: {exc}") from exc
        except (re.error, ValueError) as exc:
            raise LiveSessionError(f"pattern is not a valid regular expression: {exc}") from exc
        content = [content[index] for index, _matched in matches]
    return {
        "ok": True,
        "running": session.alive,
        "total_lines": len(content),
        "lines": content[-max(1, min(int(lines), 2000)) :],
    }


def _forget_session(session: LiveSession) -> None:
    key = _key(session.project_root)
    with _SESSIONS_GUARD:
        if _SESSIONS.get(key) is session:
            del _SESSIONS[key]


def stop(project_root: str | Path) -> dict[str, Any]:
    session = get_session(project_root)
    if session is None:
        persisted = RunSessionManager(Path(project_root)).get_current_session()
        if persisted is not None and persisted.isolated_runtime:
            return stop_persisted(project_root, persisted)
        return {"ok": True, "stopped": False, "message": "No live game was running."}
    exit_code = session.process.poll()
    snapshot_build.stop_process(session.process)
    shots = _cleanup(session)
    _forget_session(session)
    run_log = session.run_dir / "run.log"
    return {
        "ok": True,
        "stopped": True,
        "label": session.label,
        "exited_before_stop": exit_code is not None,
        "exit_code": exit_code,
        "run_log": snapshot_build._relative(session.project_root, run_log),
        **snapshot_build.screenshot_listing(session.project_root, session.run_dir / "shots"),
        # Screenshots the game saved itself that were only collected now, beyond those listed above.
        "collected_at_stop": len(shots),
    }


def stop_persisted(project_root: str | Path, persisted: Any) -> dict[str, Any]:
    """Stop only the persisted command/start identity, never Igor's shared Stop action."""
    from .runner import GameMakerRunner

    manager = RunSessionManager(Path(project_root))
    current_session = manager.get_current_session()
    if current_session is None or current_session.to_dict() != persisted.to_dict():
        return {"ok": True, "stopped": False, "message": "Original session has already been replaced or cleaned."}
    _persisted_paths(project_root, persisted)
    runner = GameMakerRunner(Path(project_root))
    processes = runner._snapshot_macos_processes()
    owned, _ = runner._tracked_macos_helper_pids(persisted, processes)
    for pid in owned:
        runner._terminate_pid(pid, "isolated runner", processes[pid])
    current = runner._snapshot_macos_processes()
    remaining, _ = runner._tracked_macos_helper_pids(persisted, current)
    if remaining:
        return {"ok": False, "stopped": False, "message": "Owned game is still exiting; retry stop."}
    manager = RunSessionManager(Path(project_root))
    current_session = manager.get_current_session()
    if current_session is None or current_session.run_id != persisted.run_id:
        # The process that started the game cleans up its own session as soon as the game exits.
        message = "Owned game stopped." if owned else "Original session has already been replaced or cleaned."
        return {"ok": True, "stopped": bool(owned), "pid": persisted.pid, "message": message}
    # Acquire in the same label->project order as start. An original live server
    # finishes its watcher first. A dead server's leases are reclaimed normally.
    label = persisted.runtime_label or "run"
    with (
        snapshot_build.label_pipeline(project_root, label, timeout_seconds=5, is_run=False),
        contextlib.ExitStack() as cleanup_stack,
    ):
        lease = project_run_lock(project_root)
        lease.acquire(timeout_seconds=5)
        cleanup_stack.callback(lease.release)
        _archive_persisted(project_root, persisted)
    return {"ok": True, "stopped": bool(owned), "pid": persisted.pid, "message": "Owned game stopped."}


def _archive_persisted(project_root: str | Path, persisted: Any) -> None:
    """Archive a dead predecessor while the caller holds the project lease."""
    manager = RunSessionManager(Path(project_root))
    current = manager.get_current_session()
    if current is None or current.to_dict() != persisted.to_dict():
        return
    save_dir, staging, log, work = _persisted_paths(project_root, persisted)
    run_dir = snapshot_build.runs_directory(project_root, persisted.runtime_label or "run")
    run_status.ensure_state_directory(run_dir)
    _archive_run_log(
        run_dir,
        log,
        label=persisted.runtime_label or "run",
        run_id=persisted.run_id,
        pid=persisted.pid,
    )
    snapshot_build.collect_screenshots(
        run_dir / "shots",
        str(project_setting(project_root, "test.screenshot_prefix", "__agent_shot_")),
        0,
        save_dir,
    )
    shutil.rmtree(staging, ignore_errors=True)
    if work is not None:
        shutil.rmtree(work, ignore_errors=True)
    manager.clear_session(persisted.run_id)


def _persisted_paths(project_root: str | Path, persisted: Any) -> tuple[Path, Path, Path | None, Path | None]:
    """Check every cleanup path before any signals, reads or removals."""
    expected_save = (
        Path.home() / "Library" / "Application Support" / f"com.gmsmcp.game.p{project_identity(project_root)}"
    ).resolve()
    save_dir = Path(persisted.runtime_save_dir or "")
    staging = Path(persisted.exe_path).parent
    log = Path(persisted.log_file) if persisted.log_file else None
    work = Path(persisted.runtime_work_dir) if persisted.runtime_work_dir else None
    # The snapshot work root comes from the launching process's environment (GMS_MCP_SNAPSHOT_WORK_DIR),
    # so check against the root saved with the session, never this process's.
    work_root = Path(persisted.runtime_work_root) if getattr(persisted, "runtime_work_root", None) else None
    if (
        not persisted.runtime_save_dir
        or save_dir.resolve() != expected_save
        or staging != staging.resolve()
        or staging.parent != expected_save
        or not staging.name.startswith("session_")
        or (log is not None and (log != staging / "debug.txt" or log.resolve() != log))
        or (
            work is not None
            and (work_root is None or work != work.resolve() or work.resolve().parent != work_root.resolve())
        )
    ):
        raise LiveSessionError("Persisted runtime paths do not match this project; preserving its files and processes.")
    return save_dir, staging, log, work


def _cleanup(session: LiveSession) -> list[Path]:
    """Keep the original files and session available until archival succeeds."""
    with session.cleanup_guard:
        if session.cleaned:
            return []
        if session.alive:
            raise LiveSessionError("The game is still running. Retry cleanup after it exits.")

        # A retry must reacquire both leases in launch order before using shared paths.
        retry = not session.lock.held
        with contextlib.ExitStack() as leases:
            for lease in (session.label_lock, session.lock):
                if not lease.held:
                    lease.acquire(timeout_seconds=5)
                leases.callback(lease.release)
            session.bridge.stop()
            manager = RunSessionManager(session.project_root)
            current = manager.get_current_session()
            if current is not None and current.run_id != session.run_id:
                return []
            if retry and current is None and session.run_id is not None:
                # Another server may already have archived this run and reused its label.
                return []

            run_status.ensure_state_directory(session.run_dir)
            archived_log = _archive_run_log(
                session.run_dir,
                session.debug_log,
                label=session.label,
                run_id=session.run_id,
                pid=session.process.pid,
            )
            shots = snapshot_build.collect_screenshots(
                session.run_dir / "shots", session.screenshot_prefix, session.started_wall, session.save_dir
            )
            if session.run_id is not None:
                manager.clear_session(session.run_id)
            if archived_log is not None:
                session.debug_log = archived_log
            shutil.rmtree(session.staging, ignore_errors=True)
            shutil.rmtree(session.work_dir, ignore_errors=True)
        session.cleaned = True
        return shots


def _watch_exit(session: LiveSession) -> None:
    while session.process.poll() is None:
        time.sleep(0.2)
    try:
        _cleanup(session)
    except (OSError, snapshot_build.SnapshotError) as exc:
        print(f"[SESSION] Archive failed. Retry with gm_game_stop. {exc}", file=sys.stderr)


def start(project_root: str | Path, **options: Any) -> dict[str, Any]:
    """Own this project's runtime and artifact label before compiling or launching."""
    snapshot_build.require_vm_runtime(options.get("runtime", "VM"))
    existing = get_session(project_root)
    if existing is not None and existing.alive:
        raise LiveSessionError(f"A live game ('{existing.label}') is already running for this project.")
    if existing is not None:
        # Finish any pending archive before competing for its label and project locks.
        _cleanup(existing)
        _forget_session(existing)
    persisted = RunSessionManager(Path(project_root)).get_current_session()
    if persisted is not None and persisted.isolated_runtime:
        current = status(project_root)
        if current.get("running"):
            raise LiveSessionError("An owned game is already running for this project. Use gm_game_stop first.")
        stop_persisted(project_root, persisted)
    label_lock = snapshot_build.pipeline_lock(project_root, options.get("label", "live"))
    lock = project_run_lock(project_root)
    timeout = float(options.get("lock_timeout_seconds", 3600.0))
    label_lock.acquire(timeout_seconds=timeout, sleep=run_status.sleep_unless_stopped)
    try:
        lock.acquire(
            timeout_seconds=timeout,
            sleep=run_status.waiting_sleep("waiting for this project's game to be free"),
        )
        try:
            # A concurrent launcher may have published a session while we waited.
            # Reconcile it under our lease before replacing its logs or metadata.
            predecessor = RunSessionManager(Path(project_root)).get_current_session()
            if predecessor is not None and predecessor.isolated_runtime:
                from .runner import GameMakerRunner

                runner = GameMakerRunner(Path(project_root))
                owned, _ = runner._tracked_macos_helper_pids(predecessor, runner._snapshot_macos_processes())
                if owned:
                    raise LiveSessionError("An owned game is already running for this project. Use gm_game_stop first.")
                _archive_persisted(project_root, predecessor)
            public = _start(project_root, lock=lock, label_lock=label_lock, **options)
            if not public.get("running"):
                lock.release()
                label_lock.release()
            return public
        except BaseException:
            lock.release()
            raise
    except BaseException:
        label_lock.release()
        raise


def stop_all() -> None:
    """Explicitly stop all games owned by this server; server exit preserves manual games."""
    for key in list(_SESSIONS):
        try:
            stop(key)
        except Exception:  # noqa: BLE001 - finish stopping independent sessions
            pass
