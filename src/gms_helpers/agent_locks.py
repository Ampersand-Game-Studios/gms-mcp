"""Cooperative locks for several agents (or people) sharing one machine and one checkout.

GameMaker work has three contended things that file-level transactions cannot protect:

* **the repository** - staging and committing while someone else stages;
* **build capacity** - each Igor build takes several cores and gigabytes of memory;
* **project runtimes** - each canonical project owns its save directory while running;
  macOS sessions use separate signed bundles, so different games can run concurrently;
* **mobile builds** - one Xcode/Gradle output directory and usually one attached device.

A lock is a directory created with ``mkdir`` (atomic on every supported filesystem). The
protocol is deliberately trivial so shell scripts can take part:

    mkdir "$LOCK_DIR/repo.lock"   # take; retry while it fails
    rmdir "$LOCK_DIR/repo.lock"   # release

A lock whose holder died is reclaimed when its owner record names a dead process on this
host, or when it is older than its stale timeout. The lock directory itself stays empty so
``rmdir`` always works; the owner record is a sibling ``<name>.owner`` file, replaced
atomically, and ignored when it is older than the lock directory (a leftover from a holder
whose lock was removed by hand).

``GMS_MCP_LOCK_DIR`` selects the directory (default ``~/.gms-mcp/locks``). Point it at an
existing team lock directory to cooperate with scripts already using this protocol.
"""

from __future__ import annotations

import errno
import warnings

import json
import os
import socket
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

_LOCK_DIR_ENV = "GMS_MCP_LOCK_DIR"
_POLL_SECONDS = 1.0
_BUILD_SLOT_POLL_SECONDS = 3.0
_SHARING_RETRY_SECONDS = 2.0
_WINDOWS = os.name == "nt"

REPOSITORY_LOCK = "repo.lock"
LEGACY_GAME_RUN_LOCK = "gamerun.lock"
MOBILE_BUILD_LOCK = "ios_build.lock"
BUILD_SLOT_PREFIX = "build_slot_"
GAME_LEASE_PREFIX = "game_"
# How old a lock must be before it is taken over when its owner cannot be inspected (another host, or no record).
DEFAULT_STALE_SECONDS = 900.0
BUILD_SLOT_STALE_SECONDS = 1200.0
GAME_LEASE_STALE_SECONDS = 4 * 3600.0


class LockTimeoutError(TimeoutError):
    """Raised with a message that says who holds the lock and what to do about it."""


def lock_directory() -> Path:
    configured = os.environ.get(_LOCK_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".gms-mcp" / "locks"


def _windows_process_alive(pid: int) -> bool:
    """Liveness check through the Win32 API.

    ``os.kill(pid, 0)`` must never be used on Windows: signal 0 is CTRL_C_EVENT there, so the
    call interrupts the console process group (including this process) instead of probing.
    """
    import ctypes

    kernel32 = getattr(ctypes, "windll").kernel32
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # Access denied means the process exists but belongs to someone else.
        return kernel32.GetLastError() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        # OverflowError: a number no process id can be, from a record this process did not write.
        return False
    return True


def _process_identity(pid: int) -> str | None:
    """Birth identity prevents a recycled PID inheriting a lock or game lease."""
    if sys.platform != "darwin":
        from .run_session import process_identity

        identity = process_identity(pid)
        return identity[0] if identity else None
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _owner_process_alive(owner: dict, key: str) -> bool:
    pid = owner.get(key)
    if not isinstance(pid, int) or not _process_alive(pid):
        return False
    expected = owner.get(f"{key}_started")
    actual = _process_identity(pid) if expected else None
    return not (expected and actual and expected != actual)


def _retry_while_shared(operation: Callable[[], object]) -> None:
    """Run a delete or replace of an owner record, waiting out Windows sharing violations.

    Contenders read the owner record while polling, and Windows refuses to delete or replace a
    file another process has open. Those reads last microseconds, so a short retry suffices.
    """
    deadline = time.monotonic() + _SHARING_RETRY_SECONDS
    while True:
        try:
            operation()
            return
        except PermissionError:
            if not _WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


class DirectoryLock:
    """One named ``mkdir`` lock."""

    def __init__(
        self,
        name: str,
        *,
        directory: Path | None = None,
        stale_seconds: float = DEFAULT_STALE_SECONDS,
        purpose: str = "",
    ):
        self.name = name
        self.directory = Path(directory) if directory is not None else lock_directory()
        self.path = self.directory / name
        self.owner_path = self.directory / f"{name}.owner"
        self.stale_seconds = stale_seconds
        self.purpose = purpose
        self.held = False
        self._token = secrets.token_hex(16)
        self.waited_seconds = 0.0

    # -- inspection -----------------------------------------------------
    def owner(self) -> dict | None:
        """The current holder's record, or None.

        A record older than the lock directory belongs to an earlier holder (someone removed the
        lock by hand with ``rmdir`` and a script took it again), so it never describes this lock.
        """
        try:
            lock_mtime = self.path.stat().st_mtime_ns
            if self.owner_path.stat().st_mtime_ns < lock_mtime:
                return None
            data = json.loads(self.owner_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _write_owner(self, record: dict) -> None:
        """Publish the owner record atomically: readers see the old record or the new one, never half."""
        temporary = self.owner_path.with_name(f".{self.owner_path.name}.{self._token}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(record, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            _retry_while_shared(lambda: os.replace(temporary, self.owner_path))
        except BaseException:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise

    def age_seconds(self) -> float | None:
        try:
            return max(0.0, time.time() - self.path.stat().st_mtime)
        except OSError:
            return None

    def heartbeat(self) -> None:
        """Show that the holder is still at work, for a contender that can only judge this lock by its age.

        The owner record is stamped with the same time as the lock: a record older than its lock
        reads as an earlier holder's, and the holder could then never release the lock.
        """
        if not self.held:
            return
        now = time.time_ns()
        for path in (self.owner_path, self.path):
            try:
                os.utime(path, ns=(now, now))
            except OSError:
                pass

    def describe(self) -> dict:
        age = self.age_seconds()
        return {
            "name": self.name,
            "held": age is not None,
            "age_seconds": None if age is None else round(age, 1),
            "owner": self.owner() if age is not None else None,
            # What the next process to want this lock would decide: its holder is gone, so it is taken over.
            "left_behind": self._is_stale(),
        }

    def _is_stale(self) -> bool:
        age = self.age_seconds()
        if age is None:
            return False
        owner = self.owner()
        if owner and owner.get("host") == socket.gethostname() and isinstance(owner.get("pid"), int):
            # A local owner is judged by its process alone: alive keeps the lock however long the
            # work takes, dead frees it at once. Age only decides for owners we cannot inspect.
            if _owner_process_alive(owner, "pid"):
                return False
            return not _owner_process_alive(owner, "supervisor_pid")
        return age > self.stale_seconds

    def _reclaim_stale(self) -> None:
        """Remove a stale lock and its owner record, one contender at a time.

        Without the mutex two contenders could both judge the old lock stale, and the slower one
        would then remove the lock the faster one had just taken (reading the dead owner's record).
        """
        mutex = self.path.with_name(self.path.name + ".reclaim")
        try:
            mutex.mkdir()
        except FileExistsError:
            # Another contender is reclaiming. A crashed reclaimer must not block for ever.
            try:
                if time.time() - mutex.stat().st_mtime > 10.0:
                    mutex.rmdir()
            except OSError:
                pass
            return
        try:
            if self._is_stale():  # re-check now that nobody else can be reclaiming
                try:
                    _retry_while_shared(self.owner_path.unlink)
                except OSError:
                    pass
                try:
                    self.path.rmdir()
                except OSError:
                    pass
        finally:
            try:
                mutex.rmdir()
            except OSError:
                pass

    # -- acquire / release ----------------------------------------------
    def try_acquire(self) -> bool:
        self.directory.mkdir(parents=True, exist_ok=True)
        if self._is_stale():
            self._reclaim_stale()
        try:
            self.path.mkdir()
        except FileExistsError:
            return False
        try:
            self._write_owner(
                {
                    "token": self._token,
                    "pid": os.getpid(),
                    "pid_started": _process_identity(os.getpid()),
                    "host": socket.gethostname(),
                    "purpose": self.purpose,
                    "acquired_at_unix": time.time(),
                }
            )
        except BaseException:
            # Without a record the lock could only be reclaimed by age, while its holder is alive:
            # give it back instead of holding an anonymous lock.
            try:
                self.path.rmdir()
            except OSError:
                pass
            raise
        self.held = True
        return True

    def acquire(
        self,
        timeout_seconds: float = 600.0,
        *,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float | None = None,
    ) -> "DirectoryLock":
        started = time.monotonic()
        interval = _POLL_SECONDS if poll_seconds is None else poll_seconds
        while not self.try_acquire():
            self.waited_seconds = time.monotonic() - started
            remaining = timeout_seconds - self.waited_seconds
            if remaining <= 0:
                raise LockTimeoutError(self._timeout_message(timeout_seconds))
            sleep(min(interval, remaining))
        self.waited_seconds = time.monotonic() - started
        return self

    def _timeout_message(self, timeout_seconds: float) -> str:
        owner = self.owner() or {}
        holder = (
            f"process {owner.get('pid')} on {owner.get('host')} ({owner.get('purpose') or 'no purpose recorded'})"
            if owner
            else "an unidentified holder (taken by a script)"
        )
        return (
            f"Timed out after {int(timeout_seconds)}s waiting for the '{self.name}' lock in {self.directory}; "
            f"it is held by {holder}. Wait for that work to finish and retry. If the holder has crashed, "
            f"the lock is reclaimed automatically after {int(self.stale_seconds)}s, or remove the directory "
            f"'{self.path.name}' there yourself once you have confirmed nothing is using it."
        )

    def bind_process(self, pid: int) -> None:
        """Keep the lease while the game lives, even if its MCP parent disappears."""
        owner = self.owner()
        if not self.held or not owner or owner.get("token") != self._token:
            raise RuntimeError("Cannot transfer an unowned game lease")
        owner["supervisor_pid"] = os.getpid()
        owner["supervisor_pid_started"] = _process_identity(os.getpid())
        owner["pid"] = int(pid)
        owner["pid_started"] = _process_identity(int(pid))
        self._write_owner(owner)

    def release(self) -> None:
        if not self.held:
            return
        mutex = self.path.with_name(self.path.name + ".reclaim")
        while True:
            try:
                mutex.mkdir()
                break
            except FileExistsError:
                try:
                    if time.time() - mutex.stat().st_mtime > 10.0:
                        mutex.rmdir()
                except OSError:
                    pass
                time.sleep(0.01)
            except OSError as exc:
                if exc.errno not in {errno.ENOSPC, errno.EDQUOT}:
                    raise
                # Keep ownership intact so a contender cannot overlap a live build.
                # Once the owner exits normal stale-lock recovery reclaims it. Never
                # replace the compiler's real diagnostic with an allocation failure.
                warnings.warn(
                    f"Could not release '{self.name}' lock: {exc}; lease retained until owner exits.", RuntimeWarning
                )
                return
        try:
            # Reclaimers use this same mutex. A delayed old cleanup can never remove
            # a replacement lease after its original process has exited.
            self.held = False
            owner = self.owner()
            if not owner or owner.get("token") != self._token:
                return
            _retry_while_shared(lambda: self.owner_path.unlink(missing_ok=True))
            try:
                self.path.rmdir()
            except FileNotFoundError:
                pass
        finally:
            try:
                mutex.rmdir()
            except OSError:
                pass

    def __enter__(self) -> "DirectoryLock":
        return self.acquire() if not self.held else self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class BuildSlot:
    """A counting semaphore made of ``build_slot_<n>`` directory locks."""

    def __init__(
        self,
        slots: int = 4,
        *,
        directory: Path | None = None,
        purpose: str = "",
        stale_seconds: float = BUILD_SLOT_STALE_SECONDS,
    ):
        self.slots = max(1, int(slots))
        self.directory = directory
        self.purpose = purpose
        self.stale_seconds = stale_seconds
        self._lock: DirectoryLock | None = None
        self.waited_seconds = 0.0

    def acquire(
        self,
        timeout_seconds: float = 3600.0,
        *,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float | None = None,
    ) -> "BuildSlot":
        started = time.monotonic()
        interval = _BUILD_SLOT_POLL_SECONDS if poll_seconds is None else poll_seconds
        while True:
            for index in range(1, self.slots + 1):
                candidate = DirectoryLock(
                    f"{BUILD_SLOT_PREFIX}{index}",
                    directory=self.directory,
                    stale_seconds=self.stale_seconds,
                    purpose=self.purpose,
                )
                if candidate.try_acquire():
                    self._lock = candidate
                    self.waited_seconds = time.monotonic() - started
                    return self
            self.waited_seconds = time.monotonic() - started
            remaining = timeout_seconds - self.waited_seconds
            if remaining <= 0:
                raise LockTimeoutError(
                    f"Timed out after {int(timeout_seconds)}s waiting for one of {self.slots} build slots in "
                    f"{self.directory or lock_directory()}. Other builds are still running; retry later "
                    "or raise build.max_parallel_builds in .gms-mcp.json if the machine has capacity."
                )
            sleep(min(interval, remaining))

    def release(self) -> None:
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def __enter__(self) -> "BuildSlot":
        return self.acquire() if self._lock is None else self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _stale_seconds_for(name: str) -> float:
    """How old a lock with no inspectable owner must be before it is taken over, by the kind its name gives."""
    if name.startswith(GAME_LEASE_PREFIX):
        return GAME_LEASE_STALE_SECONDS
    if name.startswith(BUILD_SLOT_PREFIX):
        return BUILD_SLOT_STALE_SECONDS
    return DEFAULT_STALE_SECONDS


def lock_status(slots: int = 4, *, directory: Path | None = None) -> dict:
    """Describe every shared lock so an agent can see why it is waiting."""
    base = Path(directory) if directory is not None else lock_directory()
    names = [
        REPOSITORY_LOCK,
        LEGACY_GAME_RUN_LOCK,
        MOBILE_BUILD_LOCK,
        *(f"{BUILD_SLOT_PREFIX}{i}" for i in range(1, slots + 1)),
    ]
    names.extend(sorted(path.name for path in base.glob("*.lock") if path.name not in names))
    return {
        "lock_directory": str(base),
        "locks": [
            DirectoryLock(name, directory=base, stale_seconds=_stale_seconds_for(name)).describe() for name in names
        ],
    }
