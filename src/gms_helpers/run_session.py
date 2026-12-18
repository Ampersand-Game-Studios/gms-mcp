#!/usr/bin/env python3
"""
Run Session Management for GameMaker MCP

Provides persistent session tracking for running GameMaker games.
Sessions are stored on disk so they survive:
- Multiple MCP tool calls
- MCP server restarts
- Cursor restarts

This solves the problem where gm_run_stop/gm_run_status couldn't find
the game process because the GameMakerRunner instance was recreated.
"""

import contextlib
import json
import sys
import os
import threading
import time
import subprocess
import platform
from dataclasses import dataclass, asdict, field, fields
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple

from .utils import atomic_write_text
from .mac_runtime import project_identity
from .trusted_commands import windows_system_executable


@dataclass
class RunSession:
    """Represents a running game session."""

    run_id: str
    pid: int
    exe_path: str
    project_root: str
    started_at: str
    platform_target: str = "Windows"
    runtime_type: str = "VM"
    log_file: Optional[str] = None
    bridge_port: Optional[int] = None
    isolated_runtime: bool = False
    runtime_label: Optional[str] = None
    runtime_work_dir: Optional[str] = None
    runtime_work_root: Optional[str] = None
    runtime_save_dir: Optional[str] = None
    macos_igor_pid: Optional[int] = None
    macos_igor_command: Optional[str] = None
    macos_igor_started: Optional[str] = None
    macos_launch_token: Optional[str] = None
    macos_runner_commands: Dict[str, str] = field(default_factory=dict)
    macos_tail_commands: Dict[str, str] = field(default_factory=dict)
    macos_runner_starts: Dict[str, str] = field(default_factory=dict)
    macos_tail_starts: Dict[str, str] = field(default_factory=dict)
    # Birth identity of ``pid`` recorded at launch. Signals are sent only while both still match,
    # so a recycled PID is never mistaken for the game.
    process_started: Optional[str] = None
    process_exe: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunSession":
        # Sessions written by other gms-mcp versions may carry keys this version does not know.
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


def _windows_process_identity(pid: int) -> Optional[Tuple[str, str]]:
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "windll").kernel32
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != still_active:
            return None
        creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime), buffer.value
    finally:
        kernel32.CloseHandle(handle)


def process_identity(pid: int) -> Optional[Tuple[str, str]]:
    """Return ``(start time, executable)`` for a live process, or None when it is gone or unreadable."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if platform.system() == "Windows":
        return _windows_process_identity(pid)
    proc = Path("/proc") / str(pid)
    if proc.is_dir():
        try:
            # Field 22 (starttime) counts from field 3, the first one after the parenthesised name.
            started = (proc / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[19]
            return started, os.readlink(proc / "exe")
        except (OSError, IndexError):
            return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart=", "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = result.stdout.strip().split(None, 5)
    if result.returncode != 0 or len(parts) < 6:
        return None
    return " ".join(parts[:5]), parts[5]


class RunSessionManager:
    """
    Manages persistent run sessions for GameMaker games.

    Process and cleanup authority is stored outside the project checkout. A repository
    must never be able to supply a current.json that authorizes signals or file deletion.
    """

    CURRENT_SESSION_FILE = "current.json"
    LOG_INDEX_FILE = "log_index.json"
    _run_id_lock = threading.Lock()
    _last_run_id_ns = 0

    def __init__(self, project_root: Path):
        self.project_root = Path(project_root).resolve()
        self.sessions_dir = self._state_root() / project_identity(self.project_root)

    @staticmethod
    def _state_root() -> Path:
        return Path.home() / ".gms-mcp" / "sessions"

    def _ensure_sessions_dir(self) -> Path:
        """Ensure the sessions directory exists."""
        self.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self.sessions_dir

    def _current_session_path(self) -> Path:
        """Get path to current session file."""
        return self.sessions_dir / self.CURRENT_SESSION_FILE

    def _log_index_path(self) -> Path:
        """Get path to persisted run_id -> log_file index."""
        return self.sessions_dir / self.LOG_INDEX_FILE

    def _record_log_mapping(self, run_id: str, log_file: str, *, keep: int = 20) -> None:
        """Persist run_id -> log_file mapping so gm_run_log works even after clear_session()."""
        log_path = Path(log_file)
        try:
            resolved_dir = self.sessions_dir.resolve()
            resolved_log = log_path.resolve()
            if not resolved_log.is_relative_to(resolved_dir):
                return
        except OSError:
            return
        index_path = self._log_index_path()
        entries: Dict[str, str] = {}
        if index_path.is_file() and not index_path.is_symlink():
            try:
                raw = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    entries = {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
            except (OSError, ValueError):
                entries = {}
        entries[run_id] = str(resolved_log)
        if len(entries) > keep:
            for stale_key in list(entries.keys())[:-keep]:
                entries.pop(stale_key, None)
        atomic_write_text(index_path, json.dumps(entries, indent=2) + "\n")

    def resolve_session_log(self, run_id: str) -> Optional[Path]:
        """Resolve a session's log file by run_id (active session or persisted index)."""
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            return None
        current = self.get_current_session()
        if current is not None and current.run_id == run_id and current.log_file:
            candidate = Path(current.log_file)
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        index_path = self._log_index_path()
        if index_path.is_file() and not index_path.is_symlink():
            try:
                raw = json.loads(index_path.read_text(encoding="utf-8"))
                recorded = raw.get(run_id) if isinstance(raw, dict) else None
                if isinstance(recorded, str) and recorded:
                    candidate = Path(recorded)
                    resolved_dir = self.sessions_dir.resolve()
                    if (
                        candidate.is_file()
                        and not candidate.is_symlink()
                        and candidate.resolve().is_relative_to(resolved_dir)
                    ):
                        return candidate
            except (OSError, ValueError):
                pass
        direct = self.sessions_dir / f"{run_id}.log"
        if direct.is_file() and not direct.is_symlink():
            return direct
        return None

    def resolve_live_label_log(self, label: str) -> Optional[tuple[str, Path]]:
        """If an isolated runtime session with ``label`` is active, return its (run_id, live_log)."""
        current = self.get_current_session()
        if current is None or not current.isolated_runtime or not current.log_file:
            return None
        if (current.runtime_label or "run") != label:
            return None
        candidate = Path(current.log_file)
        if candidate.is_file() and not candidate.is_symlink():
            return current.run_id, candidate
        return None

    def list_indexed_session_logs(self) -> list[tuple[str, Path]]:
        """Return valid persisted ``(run_id, log_path)`` pairs from ``log_index.json``."""
        index_path = self._log_index_path()
        if not index_path.is_file() or index_path.is_symlink():
            return []
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, dict):
            return []
        resolved_dir = self.sessions_dir.resolve()
        results: list[tuple[str, Path]] = []
        for run_id, recorded in raw.items():
            if not isinstance(run_id, str) or not isinstance(recorded, str) or not recorded:
                continue
            candidate = Path(recorded)
            try:
                if (
                    candidate.is_file()
                    and not candidate.is_symlink()
                    and candidate.resolve().is_relative_to(resolved_dir)
                ):
                    results.append((run_id, candidate))
            except OSError:
                continue
        return results

    def new_log_path(self, keep: int = 10) -> Path:
        """Return a fresh log path for a background run's output, keeping only the newest ``keep`` logs."""
        sessions_dir = self._ensure_sessions_dir()
        logs = sorted(sessions_dir.glob("run_*.log"), key=lambda path: path.name)
        for old in logs[: max(0, len(logs) - (keep - 1))]:
            old.unlink(missing_ok=True)
        return sessions_dir / f"{self._generate_run_id()}.log"

    def _generate_run_id(self) -> str:
        """Generate a unique run ID."""
        # On Windows, time.time_ns() can return the same value for back-to-back calls in
        # fast unit tests. Ensure uniqueness within this process by enforcing a strictly
        # increasing counter when needed.
        cls = type(self)
        with cls._run_id_lock:
            ns = time.time_ns()
            if ns <= cls._last_run_id_ns:
                ns = cls._last_run_id_ns + 1
            cls._last_run_id_ns = ns
        return f"run_{ns}"

    def create_session(
        self,
        pid: int,
        exe_path: str,
        platform_target: str = "Windows",
        runtime_type: str = "VM",
        log_file: Optional[str] = None,
        bridge_port: Optional[int] = None,
        isolated_runtime: bool = False,
        runtime_label: Optional[str] = None,
        runtime_work_dir: Optional[str] = None,
        runtime_work_root: Optional[str] = None,
        runtime_save_dir: Optional[str] = None,
        macos_igor_pid: Optional[int] = None,
        macos_igor_command: Optional[str] = None,
        macos_igor_started: Optional[str] = None,
        macos_launch_token: Optional[str] = None,
        macos_runner_commands: Optional[Dict[str, str]] = None,
        macos_tail_commands: Optional[Dict[str, str]] = None,
        macos_runner_starts: Optional[Dict[str, str]] = None,
        macos_tail_starts: Optional[Dict[str, str]] = None,
    ) -> RunSession:
        """
        Create and persist a new run session.

        Args:
            pid: Process ID of the running game
            exe_path: Path to the game executable
            platform_target: Target platform
            runtime_type: VM or YYC
            log_file: Optional path to log file
            bridge_port: Optional bridge server port

        Returns:
            The created RunSession
        """
        self._ensure_sessions_dir()
        # Isolated macOS sessions record their own runner identities (macos_runner_*).
        identity = None if isolated_runtime else process_identity(pid)

        session = RunSession(
            run_id=self._generate_run_id(),
            pid=pid,
            exe_path=str(exe_path),
            project_root=str(self.project_root),
            started_at=datetime.now().isoformat(),
            platform_target=platform_target,
            runtime_type=runtime_type,
            log_file=log_file,
            bridge_port=bridge_port,
            isolated_runtime=isolated_runtime,
            runtime_label=runtime_label,
            runtime_work_dir=runtime_work_dir,
            runtime_work_root=runtime_work_root,
            runtime_save_dir=runtime_save_dir,
            macos_igor_pid=macos_igor_pid,
            macos_igor_command=macos_igor_command,
            macos_igor_started=macos_igor_started,
            macos_launch_token=macos_launch_token,
            macos_runner_commands=dict(macos_runner_commands or {}),
            macos_tail_commands=dict(macos_tail_commands or {}),
            macos_runner_starts=dict(macos_runner_starts or {}),
            macos_tail_starts=dict(macos_tail_starts or {}),
            process_started=identity[0] if identity else None,
            process_exe=identity[1] if identity else None,
        )

        self._prune_stop_markers()

        # Write session to disk
        session_path = self._current_session_path()
        atomic_write_text(session_path, json.dumps(session.to_dict(), indent=2) + "\n")
        if log_file:
            self._record_log_mapping(session.run_id, log_file)

        print(f"[SESSION] Created session {session.run_id} (PID: {pid})", file=sys.stderr)
        return session

    def get_current_session(self) -> Optional[RunSession]:
        """
        Get the current run session, if any.

        Returns:
            RunSession if one exists, None otherwise
        """
        session_path = self._current_session_path()

        if not session_path.exists():
            return None

        try:
            with open(session_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            session = RunSession.from_dict(data)
            if session.project_root != str(self.project_root):
                raise ValueError("Session belongs to a different project")
            return session
        except (ValueError, KeyError, TypeError) as e:
            print(f"[SESSION] Failed to read session file: {e}", file=sys.stderr)
            return None

    def clear_session(self, run_id: str) -> bool:
        """
        Clear the current session file if it still records ``run_id``.

        A newer run that replaced it is left alone, and concurrent stops may both try.

        Returns:
            True if cleared, False if no matching session existed
        """
        current = self.get_current_session()
        if current is None or current.run_id != run_id:
            return False
        self._current_session_path().unlink(missing_ok=True)
        print("[SESSION] Cleared current session", file=sys.stderr)
        return True

    def _stop_marker_path(self, run_id: str) -> Path:
        return self.sessions_dir / f"stop-{run_id}"

    def _mark_stop_requested(self, run_id: str) -> None:
        """Record that ``run_id`` is being stopped on purpose, before any signal is sent.

        A foreground run waiting on the game reads this to report the stop as a stop rather
        than as a failed run: a stopped Windows game exits with code 1, like a crash.
        """
        self._ensure_sessions_dir()
        self._stop_marker_path(run_id).touch()

    def _discard_stop_request(self, run_id: str) -> None:
        self._stop_marker_path(run_id).unlink(missing_ok=True)

    def consume_stop_request(self, run_id: str) -> bool:
        """True once if ``run_id`` was stopped on purpose; the record is removed."""
        marker = self._stop_marker_path(run_id)
        try:
            marker.unlink()
        except FileNotFoundError:
            return False
        return True

    def _prune_stop_markers(self, max_age_seconds: float = 3600) -> None:
        # A background run has no waiter to read its marker.
        cutoff = time.time() - max_age_seconds
        for marker in self.sessions_dir.glob("stop-*"):
            with contextlib.suppress(OSError):
                if marker.stat().st_mtime < cutoff:
                    marker.unlink()

    def owns_process(self, session: RunSession) -> bool:
        """True only while ``session.pid`` is still the process recorded at launch."""
        if not session.process_started or not session.process_exe:
            return False
        return process_identity(session.pid) == (session.process_started, session.process_exe)

    def is_process_alive(self, pid: int) -> bool:
        """
        Check if a process with the given PID is still running.

        Args:
            pid: Process ID to check

        Returns:
            True if process is running, False otherwise
        """
        try:
            if platform.system() == "Windows":
                # On Windows, use tasklist to check if PID exists
                result = subprocess.run(
                    [windows_system_executable("tasklist.exe"), "/FI", f"PID eq {pid}", "/NH"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                # If PID is found, tasklist returns a line with the PID
                return str(pid) in result.stdout
            else:
                # On Unix, send signal 0 to check if process exists
                os.kill(pid, 0)
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError):
            return False
        except OSError:
            # Process doesn't exist
            return False
        except Exception:
            return False

    def kill_process(self, session: RunSession, force: bool = False) -> bool:
        """
        Kill the session's process (and its children) if it is still the recorded process.

        Args:
            session: Session whose launch identity must still match
            force: If True, force kill immediately

        Returns:
            True if a signal was sent, False otherwise
        """
        pid = session.pid
        if not self.owns_process(session):
            return False
        try:
            if platform.system() == "Windows":
                # Use taskkill on Windows
                args = [windows_system_executable("taskkill.exe")]
                if force:
                    args.append("/F")
                args.extend(["/PID", str(pid), "/T"])  # /T kills child processes too

                result = subprocess.run(args, capture_output=True, text=True, timeout=10)
                return result.returncode == 0
            else:
                # On Unix, use signals
                import signal

                sig_term = getattr(signal, "SIGTERM", 15)
                sig_kill = getattr(signal, "SIGKILL", sig_term)
                sig = sig_kill if force else sig_term

                try:
                    process_group = os.getpgid(pid)
                    current_pgid = os.getpgrp()

                    # Signal the whole group only when the run leads a group of its own (it was
                    # started in a new session). A run that inherited its launcher's group shares
                    # it with that launcher (an MCP server, its client, a shell) and anything else
                    # it started, so only the recorded process and what it started are signalled:
                    # a foreground Igor's game is its child. Children are listed before the signal,
                    # since once Igor exits they are no longer linked to it.
                    if process_group == pid and process_group != current_pgid:
                        os.killpg(process_group, sig)
                    else:
                        from .transactions import _descendant_pids

                        descendants = _descendant_pids(pid)
                        os.kill(pid, sig)
                        for child in descendants:
                            with contextlib.suppress(ProcessLookupError, PermissionError):
                                os.kill(child, sig)
                except ProcessLookupError:
                    # Process may have already exited.
                    return False
                except AttributeError:
                    # Some platforms may not support process groups; fallback to direct kill.
                    os.kill(pid, sig)
                return True
        except Exception as e:
            print(f"[SESSION] Failed to kill process {pid}: {e}", file=sys.stderr)
            return False

    def get_session_status(self) -> Dict[str, Any]:
        """
        Get the status of the current session.

        Returns:
            Dict with session info and running status
        """
        session = self.get_current_session()

        if not session:
            return {
                "has_session": False,
                "running": False,
                "message": "No game session found",
            }

        if session.isolated_runtime:
            from .runner import GameMakerRunner

            runner = GameMakerRunner(self.project_root)
            owned, _ = runner._tracked_macos_helper_pids(session, runner._snapshot_macos_processes())
            is_running = session.pid in owned
        else:
            is_running = self.owns_process(session)

        return {
            "has_session": True,
            "running": is_running,
            "run_id": session.run_id,
            "pid": session.pid,
            "exe_path": session.exe_path,
            "started_at": session.started_at,
            "platform": session.platform_target,
            "runtime": session.runtime_type,
            "log_file": session.log_file,
            "bridge_port": session.bridge_port,
            "message": f"Game is {'running' if is_running else 'not running'} (PID: {session.pid})",
        }

    def stop_game(self) -> Dict[str, Any]:
        """
        Stop the currently running game.

        Returns:
            Dict with result of stop operation
        """
        session = self.get_current_session()

        if not session:
            # Nothing is running, which is what a stop asks for (a foreground run clears its own session on exit).
            return {
                "ok": True,
                "stopped": False,
                "message": "No game is running for this project; nothing to stop.",
            }

        pid = session.pid

        if not self.owns_process(session):
            # The game exited, or its PID now belongs to an unrelated process: never signal it.
            self.clear_session(session.run_id)
            return {
                "ok": True,
                "message": f"Game (PID: {pid}) was already stopped. Cleaned up session.",
            }

        # Try graceful termination first
        print(f"[STOP] Stopping game (PID: {pid})...")
        self._mark_stop_requested(session.run_id)

        if self.kill_process(session, force=False):
            # Wait a moment for graceful shutdown
            time.sleep(0.5)

            if not self.owns_process(session):
                self.clear_session(session.run_id)
                return {
                    "ok": True,
                    "message": f"Game (PID: {pid}) stopped successfully.",
                }

        # Force kill if still running
        print(f"[STOP] Forcing kill of game (PID: {pid})...")
        if self.kill_process(session, force=True):
            time.sleep(0.3)
            self.clear_session(session.run_id)
            return {
                "ok": True,
                "message": f"Game (PID: {pid}) force-killed.",
            }
        if not self.owns_process(session):
            self.clear_session(session.run_id)
            return {"ok": True, "message": f"Game (PID: {pid}) stopped."}

        self._discard_stop_request(session.run_id)
        return {
            "ok": False,
            "message": f"Failed to stop game (PID: {pid}). Process may still be running.",
        }


def get_session_manager(project_root: str = ".") -> RunSessionManager:
    """
    Get a RunSessionManager for the given project root.

    Args:
        project_root: Path to project root (default: current directory)

    Returns:
        RunSessionManager instance
    """
    return RunSessionManager(Path(project_root).resolve())
