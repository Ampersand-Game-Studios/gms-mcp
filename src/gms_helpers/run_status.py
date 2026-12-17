"""Where a labelled build, test or game start has got to, for callers that are not waiting on it.

A build can take minutes, and a client may show nothing while a tool call is pending. Each run
therefore records its current stage in its run directory (``.gms_mcp/runs/<label>/status.json``)
and, when it ends, its result (``result.json``). Anything can read them: the same session while
the build runs in the background, a second call made beside a blocking one, or another session.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .agent_locks import _retry_while_shared
from .path_safety import is_link_or_junction

STATUS_FILE = "status.json"
RESULT_FILE = "result.json"
# Names a file, in a private folder of the process that started this one, where a build run in a
# child process says which log its compiler is writing, so the parent can show the log's last lines.
LIVE_LOG_HINT_ENV = "GMS_MCP_LIVE_LOG_HINT"
# Printed about once a second by the test prelude so a followed run can show the frame it has reached.
TEST_FRAME_MARKER = "[TEST_FRAME]"
# The compiler prints one of these for every macro of an extension that does not target the platform
# being built: dozens in a project with store or platform extensions, and nothing to act on.
OTHER_TARGET_WARNING = "not available for this target"
_VERSION = 1


class RunStopped(Exception):
    """Raised inside a run to unwind it after a stop was requested."""


def ensure_state_directory(directory: Path) -> None:
    """Create a state or artifact directory, keeping project-local state out of Git.

    Some callers also accept standalone log directories outside .gms_mcp.
    """
    state = next((path for path in (directory, *directory.parents) if path.name == ".gms_mcp"), None)
    if state is None:
        directory.mkdir(parents=True, exist_ok=True)
        return

    current = state
    _ensure_plain_directory(current, parents=True)
    _ensure_ignore_file(state)
    for part in directory.relative_to(state).parts:
        current /= part
        _ensure_plain_directory(current)


def _ensure_plain_directory(path: Path, *, parents: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        with contextlib.suppress(FileExistsError):
            path.mkdir(parents=parents)
        info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or is_link_or_junction(info):
        raise OSError("Project state must be a plain directory.")


def _ensure_ignore_file(state: Path) -> None:
    ignore = state / ".gitignore"
    try:
        ignore.lstat()
    except FileNotFoundError:
        pass
    else:
        return

    # Exclusive creation leaves existing files and even dangling links untouched.
    # Pin the parent on systems supporting relative opens so it cannot be swapped for a link.
    with contextlib.ExitStack() as stack:
        parent_fd = None
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            parent_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent_fd)
            ignore = Path(".gitignore")
        try:
            descriptor = os.open(ignore, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(b"*\n")


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace ``path`` in one step, never writing through a link someone placed there."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        # Windows refuses to replace a file another process has open, and a follower reads this
        # one several times a second. The reads are brief, so a short retry gets the write through.
        _retry_while_shared(lambda: os.replace(temporary, path))
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class RunTracker:
    """Records one run's stages and result, and carries a stop request to it."""

    def __init__(self, directory: Path, label: str, operation: str) -> None:
        self.directory = Path(directory)
        self.label = label
        self.operation = operation
        self.started_at = time.time()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # A run owns its directory only once it holds its label. Until then another run with the
        # same label may be writing there, and this one records nothing.
        self._owns_directory = False
        self._stage_seconds: dict[str, float] = {}
        self._state: dict[str, Any] = {
            "version": _VERSION,
            "state": "running",
            "operation": operation,
            "label": label,
            "pid": os.getpid(),
            "started_at": self.started_at,
        }

    @property
    def recorded(self) -> bool:
        """Whether this run's own record is on disk, so it can be looked up there once forgotten."""
        return self._owns_directory

    def stage(self, name: str, **details: Any) -> None:
        """Record what the run is doing now. Details replace those of the previous stage."""
        now = time.time()
        with self._lock:
            if self._state.get("state") != "running":
                return
            if not self._owns_directory:
                self._owns_directory = True
                # A result left by an earlier run with this label would otherwise read as this run's.
                with contextlib.suppress(OSError):
                    ensure_state_directory(self.directory)
                    _retry_while_shared((self.directory / RESULT_FILE).unlink)
            self._close_stage(now)
            kept = {key: self._state[key] for key in ("version", "state", "operation", "label", "pid", "started_at")}
            self._state = {**kept, "stage": name, "stage_started_at": now, "updated_at": now, **details}
            if self._stage_seconds:
                # The stages already passed, so one that came and went between two looks is still seen.
                self._state["stages_done"] = {key: round(value, 1) for key, value in self._stage_seconds.items()}
            self._save()

    def detail(self, **details: Any) -> None:
        """Add to what is known about the current stage (for example where its log is) without leaving it."""
        with self._lock:
            if self._state.get("state") != "running" or "stage" not in self._state:
                return
            self._state.update(details, updated_at=time.time())
            self._save()

    def finish(self, result: dict[str, Any]) -> None:
        """Record the result. After this the run reads as finished wherever it is looked up."""
        now = time.time()
        with self._lock:
            if self._owns_directory and not self._still_recorded_here():
                # The label was given back before this point, and another run has taken it and
                # begun its own record. Writing now would put this run's result over that one.
                self._owns_directory = False
            if self._owns_directory:
                with contextlib.suppress(OSError, TypeError, ValueError):
                    from gms_mcp.server.results import public_mcp_result

                    ensure_state_directory(self.directory)
                    # Always use public diagnostics on disk, even for a local debug session.
                    public = public_mcp_result(result, project_root=self.directory.parent.parent.parent)
                    _write_json(self.directory / RESULT_FILE, public)
            self._close_stage(now)
            self._state = {
                **{key: self._state[key] for key in ("version", "operation", "label", "pid", "started_at")},
                "state": "finished",
                "finished_at": now,
                "updated_at": now,
                "last_stage": self._state.get("stage"),
                # Where the run's time went, by stage, in the order the stages were first entered.
                "stages": {name: round(seconds, 1) for name, seconds in self._stage_seconds.items()},
                "outcome": {"ok": bool(result.get("ok")), "status": result.get("status")},
            }
            if self._owns_directory:
                self._save()

    def _still_recorded_here(self) -> bool:
        """Whether the status file in the run directory is still this run's own."""
        saved = _read_json(self.directory / STATUS_FILE)
        if saved is None:
            return True
        return saved.get("pid") == os.getpid() and saved.get("started_at") == self.started_at

    def snapshot(self) -> dict[str, Any]:
        """The state as this process knows it, which is ahead of the file while the label is awaited."""
        with self._lock:
            return dict(self._state)

    def _close_stage(self, now: float) -> None:
        name, began = self._state.get("stage"), self._state.get("stage_started_at")
        if isinstance(name, str) and isinstance(began, (int, float)):
            self._stage_seconds[name] = self._stage_seconds.get(name, 0.0) + max(0.0, now - began)

    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    def _save(self) -> None:
        # Losing a status update must never fail the build it describes.
        with contextlib.suppress(OSError):
            ensure_state_directory(self.directory)
            _write_json(self.directory / STATUS_FILE, self._state)


_CURRENT: contextvars.ContextVar[RunTracker | None] = contextvars.ContextVar("gms_run_tracker", default=None)


def current() -> RunTracker | None:
    return _CURRENT.get()


def report_stage(name: str, **details: Any) -> None:
    """Record the current stage of the run this code is part of, if it is being tracked.

    Call it only while holding the run's label: the first stage claims the run directory.
    """
    tracker = _CURRENT.get()
    if tracker is not None:
        tracker.stage(name, **details)


def report_detail(**details: Any) -> None:
    """Add a detail to the current stage of the run this code is part of, if it is being tracked."""
    tracker = _CURRENT.get()
    if tracker is not None:
        tracker.detail(**details)


def publish_live_log(log_path: Path | str) -> None:
    """Tell the process that started this one which log the compiler is writing, if it asked."""
    hint = os.environ.get(LIVE_LOG_HINT_ENV, "").strip()
    if hint:
        with contextlib.suppress(OSError):
            _write_json(Path(hint), {"live_log": str(log_path)})


def read_live_log_hint(hint: Path | str) -> str | None:
    data = _read_json(Path(hint))
    path = data.get("live_log") if data else None
    return path if isinstance(path, str) and path else None


def stop_requested() -> bool:
    tracker = _CURRENT.get()
    return tracker is not None and tracker.stop_requested


def raise_if_stopped() -> None:
    if stop_requested():
        raise RunStopped("The run was stopped on request.")


def sleep_unless_stopped(seconds: float) -> None:
    """Sleep until ``seconds`` have passed, unwinding immediately when a stop is requested."""
    tracker = _CURRENT.get()
    if tracker is None:
        if seconds > 0:
            time.sleep(seconds)
        return
    if tracker._stop.wait(timeout=max(0.0, seconds)):
        raise RunStopped("The run was stopped on request.")


def waiting_sleep(stage: str, **details: Any):
    """A sleep function for a lock wait that names the wait as a stage only if there is one.

    A lock that is free is taken without sleeping, and a run that never waited should not say it did.
    """
    reported = False

    def sleep(seconds: float) -> None:
        nonlocal reported
        if not reported:
            reported = True
            report_stage(stage, **details)
        sleep_unless_stopped(seconds)

    return sleep


@contextlib.contextmanager
def track_run(directory: Path, label: str, operation: str) -> Iterator[RunTracker]:
    """Track a run for its duration. A run started inside another tracked run joins it."""
    existing = _CURRENT.get()
    if existing is not None:
        yield existing
        return
    tracker = RunTracker(directory, label, operation)
    token = _CURRENT.set(tracker)
    try:
        yield tracker
    finally:
        _CURRENT.reset(token)


def read_status(directory: Path) -> dict[str, Any] | None:
    return _read_json(Path(directory) / STATUS_FILE)


def read_result(directory: Path) -> dict[str, Any] | None:
    return _read_json(Path(directory) / RESULT_FILE)
