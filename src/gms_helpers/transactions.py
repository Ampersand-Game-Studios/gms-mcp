"""Transactional safety helpers for GameMaker project mutations."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import re
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, Iterable, Iterator, List, TextIO, Tuple, TypeVar

from .exceptions import GMSError, ValidationError
from .gamemaker_machine_lock import GameMakerMachineLock, _lock_path
from .run_status import ensure_state_directory
from .trusted_commands import windows_system_executable
from .path_safety import (
    ProjectView,
    current_project_view,
    look_again,
    paths_that_may_differ,
    project_tree_entries,
)
from .utils import load_json_loose


_IGNORED_DIR_NAMES = {
    ".git",
    ".gms_mcp",
    ".gms-mcp",
    ".gml_index_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "output",
}
_IGNORED_FILE_NAMES = {
    ".coverage",
    ".gml_index_cache.json",
    "mcp_tool_smoke_report.json",
}

_TRANSACTION_JOURNAL_ENV = "GMS_MCP_TRANSACTION_JOURNAL"
_TRANSACTION_ROOT_ENV = "GMS_MCP_TRANSACTION_ROOT"
_TRANSACTION_BACKUP_ENV = "GMS_MCP_TRANSACTION_BACKUP_ROOT"
_PROJECT_LOCKS: Dict[str, threading.Lock] = {}
_PROJECT_LOCKS_GUARD = threading.Lock()
_JOURNAL_WRITE_GUARD = threading.Lock()
_AUDIT_HOOK_GUARD = threading.Lock()
_AUDIT_HOOK_INSTALLED = False
_ThreadResult = TypeVar("_ThreadResult")
_WINDOWS_DEVICE_NAMES = {
    "aux",
    "con",
    "nul",
    "prn",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}


async def _run_thread_shielded(callable_to_run: Callable[[], _ThreadResult]) -> _ThreadResult:
    """Finish transaction I/O before propagating task cancellation."""
    thread_task = asyncio.create_task(asyncio.to_thread(callable_to_run))
    try:
        return await asyncio.shield(thread_task)
    except asyncio.CancelledError as cancellation:
        try:
            await thread_task
        finally:
            raise cancellation


@dataclass
class _TransactionJournalContext:
    project_root: Path
    journal_path: Path
    backup_root: Path
    seen_paths: set[str] = field(default_factory=set)
    machine_lock_path: Path | None = None
    # tempfile probes its candidate directories while holding a non-reentrant lock.
    # Resolve this before activating the audit context, never from an open hook.
    temporary_root: Path = field(default_factory=lambda: Path(tempfile.gettempdir()).resolve(strict=False))


_ACTIVE_TRANSACTION: contextvars.ContextVar[_TransactionJournalContext | None] = contextvars.ContextVar(
    "gms_mcp_active_transaction",
    default=None,
)


_PROJECT_LOCK_TIMEOUT_ENV = "GMS_MCP_PROJECT_LOCK_TIMEOUT_SECONDS"
_PROJECT_LOCK_POLL_SECONDS = 0.05


def _project_lock_timeout_seconds() -> float:
    """How long a mutation waits for another one on the same project (default 600s, as DirectoryLock)."""
    raw = os.environ.get(_PROJECT_LOCK_TIMEOUT_ENV, "").strip()
    if not raw:
        return 600.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        raise ValidationError(f"{_PROJECT_LOCK_TIMEOUT_ENV} must be a number of seconds, not {raw!r}.") from None


def _lock_holder_record(lock_file: TextIO) -> Any:
    """The JSON a holder wrote into the lock file (best effort; it may be mid-write or locked)."""
    try:
        lock_file.seek(0)
        text = lock_file.read(4096)
    except OSError:
        return None
    try:
        return json.loads(text) if text.strip("\0 \n") else None
    except ValueError:
        return text.strip("\0 \n") or None


class _ProjectMutationLock:
    """One project-wide lock shared by threads and cooperating processes."""

    def __init__(
        self,
        project_root: Path,
        tool_name: str,
        *,
        timeout_seconds: float | None = None,
        repository_lock: bool = False,
    ):
        self.project_root = project_root
        self.tool_name = tool_name
        self.repository_lock = repository_lock
        self.timeout_seconds = _project_lock_timeout_seconds() if timeout_seconds is None else timeout_seconds
        self._thread_lock: threading.Lock | None = None
        self._lock_file: TextIO | None = None
        self._acquired = False
        self._shared_lock: Any = None

    def _timeout_error(self, lock_path: Path, holder: Any) -> Exception:
        from .agent_locks import LockTimeoutError

        described = json.dumps(holder, sort_keys=True) if holder is not None else "an unidentified holder"
        return LockTimeoutError(
            f"Timed out after {self.timeout_seconds:g}s waiting for the project lock {lock_path} "
            f"({self.tool_name}); it is held by {described}. Another mutation of this project is still "
            f"running: wait for it and retry, or raise {_PROJECT_LOCK_TIMEOUT_ENV}. If that process has "
            "exited, the operating system has already released its lock."
        )

    def acquire(self) -> None:
        deadline = time.monotonic() + self.timeout_seconds
        lock_path = self.project_root / ".gms_mcp" / "locks" / "project-mutation.lock"
        key = os.path.normcase(str(self.project_root.resolve()))
        with _PROJECT_LOCKS_GUARD:
            thread_lock = _PROJECT_LOCKS.setdefault(key, threading.Lock())
        if not thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            holder = None
            try:
                with lock_path.open("r", encoding="utf-8") as stream:
                    holder = _lock_holder_record(stream)
            except OSError:
                pass
            raise self._timeout_error(lock_path, holder)
        self._thread_lock = thread_lock

        try:
            if self.repository_lock or os.environ.get("GMS_MCP_LOCK_DIR", "").strip():
                # A team lock directory is configured: scripts that edit the project file
                # take its repo.lock, so project mutations must take it too. Staging always
                # takes it (repository_lock), since several projects can share one repository.
                from .agent_locks import REPOSITORY_LOCK, DirectoryLock

                shared_lock = DirectoryLock(REPOSITORY_LOCK, purpose=f"project mutation {self.tool_name}")
                shared_lock.acquire(timeout_seconds=max(0.0, deadline - time.monotonic()))
                self._shared_lock = shared_lock
            lock_dir = lock_path.parent
            ensure_state_directory(lock_dir)
            lock_file = lock_path.open("a+", encoding="utf-8")
            self._lock_file = lock_file
            if not self._acquire_os_lock(lock_file, deadline=deadline):
                raise self._timeout_error(lock_path, _lock_holder_record(lock_file))
            self._acquired = True
            lock_file.seek(0)
            lock_file.truncate()
            json.dump(
                {
                    "pid": os.getpid(),
                    "tool": self.tool_name,
                    "acquired_at_unix": time.time(),
                },
                lock_file,
                sort_keys=True,
            )
            lock_file.flush()
        except Exception:
            self.release()
            raise

    @staticmethod
    def _acquire_os_lock(lock_file: TextIO, *, deadline: float) -> bool:
        """Take the OS lock, polling until ``deadline`` (``time.monotonic``); False when it passed."""
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write("\0")
                lock_file.flush()
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    return True
                except OSError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(_PROJECT_LOCK_POLL_SECONDS)

        import fcntl

        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(_PROJECT_LOCK_POLL_SECONDS)

    def release(self) -> None:
        lock_file = self._lock_file
        self._lock_file = None
        if lock_file is not None:
            try:
                if self._acquired:
                    if os.name == "nt":
                        import msvcrt

                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()

        self._acquired = False
        shared_lock = self._shared_lock
        self._shared_lock = None
        if shared_lock is not None:
            shared_lock.release()
        thread_lock = self._thread_lock
        self._thread_lock = None
        if thread_lock is not None:
            thread_lock.release()


@contextmanager
def project_mutation_lock(
    project_root: str | Path,
    tool_name: str,
    *,
    timeout_seconds: float | None = None,
    repository_lock: bool = False,
) -> Iterator[None]:
    """Hold the project-wide mutation lock that every ``GameMakerProjectTransaction`` takes.

    Use it for project-file work that runs outside a transaction (staging, for example) so it
    never interleaves with a mutation. ``repository_lock`` also takes the shared ``repo.lock``
    (always taken when ``GMS_MCP_LOCK_DIR`` is set). Not reentrant: never call it while a
    transaction on the same project is open in this thread.
    """
    lock = _ProjectMutationLock(
        Path(project_root).resolve(), tool_name, timeout_seconds=timeout_seconds, repository_lock=repository_lock
    )
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _lexical_absolute_path(raw_path: Any, dir_fd: Any = None) -> Path | None:
    if not isinstance(raw_path, (str, bytes, os.PathLike)):
        return None
    try:
        path = Path(os.fsdecode(raw_path))
        if not path.is_absolute():
            base = Path.cwd()
            if isinstance(dir_fd, int) and dir_fd >= 0:
                if sys.platform == "darwin":
                    import fcntl

                    raw_base = fcntl.fcntl(dir_fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
                    base = Path(os.fsdecode(raw_base.split(b"\0", 1)[0]))
                else:
                    for fd_root in (Path("/proc/self/fd"), Path("/dev/fd")):
                        fd_path = fd_root / str(dir_fd)
                        if fd_path.is_symlink():
                            base = fd_path.resolve(strict=True)
                            break
                    else:
                        return None
            path = base / path
        return Path(os.path.abspath(path))
    except (OSError, TypeError, ValueError):
        return None


def _audit_absolute_path(raw_path: Any, dir_fd: Any = None) -> Path | None:
    path = _lexical_absolute_path(raw_path, dir_fd)
    if path is None:
        return None
    try:
        # Resolve parent directories to enforce the project boundary without
        # following the final path when it is itself a symlink being changed.
        return path.parent.resolve(strict=False) / path.name
    except (OSError, TypeError, ValueError):
        return None


def _is_bytecode_cache_path(resolved: Path) -> bool:
    """Name what importing a module writes: the cache directory, the bytecode file and its atomic temporary."""
    if sys.pycache_prefix and resolved.is_relative_to(Path(sys.pycache_prefix).resolve(strict=False)):
        return True
    if resolved.name == "__pycache__":
        return True
    return resolved.parent.name == "__pycache__" and re.fullmatch(r".+\.pyc(?:\.\d+)?", resolved.name) is not None


def _is_tool_infrastructure_path(resolved: Path, temporary_root: Path) -> bool:
    """Name the tool's own writes outside a project: private state, its temp directories and bytecode."""
    if str(resolved) == os.devnull or _is_bytecode_cache_path(resolved):
        return True
    state_root = (Path.home() / ".gms-mcp").resolve(strict=False)
    if resolved.is_relative_to(state_root):
        # The user config chooses programs to run, so a project mutation must never reach it.
        return resolved != state_root / "config.json"
    lock_directory = os.environ.get("GMS_MCP_LOCK_DIR", "").strip()
    if lock_directory and resolved.is_relative_to(Path(lock_directory).expanduser().resolve(strict=False)):
        return True
    if resolved.is_relative_to(temporary_root) and resolved != temporary_root:
        return resolved.relative_to(temporary_root).parts[0].startswith("gms-mcp-")
    return False


def _journal_relative_path(
    context: _TransactionJournalContext,
    raw_path: Any,
    dir_fd: Any = None,
) -> str | None:
    if isinstance(raw_path, int):
        return None
    try:
        decoded = os.fsdecode(raw_path)
        if os.name == "nt" and decoded.casefold() == os.devnull.casefold():
            # Windows names the null device `nul`; subprocess DEVNULL opens it.
            return None
        raw_name = decoded.replace("/", "\\").rsplit("\\", 1)[-1].rstrip(" .")
        if os.name == "nt" and raw_name.split(".", 1)[0].casefold() in _WINDOWS_DEVICE_NAMES:
            raise ValidationError("Project mutation blocked: Windows device paths are forbidden")
        lexical = _lexical_absolute_path(raw_path, dir_fd)
        if lexical is None:
            raise ValidationError("Project mutation blocked: cannot resolve write path")
        resolved = _audit_absolute_path(raw_path, dir_fd)
        if resolved is None:
            raise ValidationError("Project mutation blocked: cannot resolve write path")
        try:
            lexical.relative_to(context.project_root)
            lexical_is_project_path = True
        except ValueError:
            lexical_is_project_path = False
        try:
            resolved.relative_to(context.project_root)
        except ValueError:
            if lexical_is_project_path:
                raise ValidationError("Project mutation blocked: a project path resolves outside the approved root")
            lock = context.machine_lock_path
            if lock is not None and resolved.parent == lock.parent:
                temporary = rf"\.{re.escape(lock.name)}\.delegation\.{os.getpid()}\.[0-9a-f]{{16}}\.tmp"
                if resolved.name in {lock.name, lock.name + ".delegation"} or re.fullmatch(temporary, resolved.name):
                    return None
            if _is_tool_infrastructure_path(resolved, context.temporary_root):
                return None
            infrastructure = (
                context.journal_path,
                context.backup_root,
                context.journal_path.parent / "participant.lock",
            )
            if any(
                resolved == allowed or (allowed == context.backup_root and resolved.is_relative_to(allowed))
                for allowed in infrastructure
            ):
                return None
            raise ValidationError("Project mutation blocked: writes outside the approved project root are forbidden")
        try:
            lexical.resolve(strict=False).relative_to(context.project_root)
        except (OSError, ValueError):
            raise ValidationError("Project mutation blocked: a project path resolves outside the approved root")
        relative = resolved.relative_to(context.project_root).as_posix()
    except (OSError, TypeError, ValueError) as exc:
        raise ValidationError("Project mutation blocked: cannot resolve write path") from exc
    if not relative or relative == "." or _is_ignored_path(Path(relative)):
        return None
    return relative


def _append_journal_path(
    context: _TransactionJournalContext,
    raw_path: Any,
    event: str,
    dir_fd: Any = None,
) -> None:
    relative = _journal_relative_path(context, raw_path, dir_fd)
    if relative is None:
        return
    look_again()
    with _JOURNAL_WRITE_GUARD:
        if relative in context.seen_paths:
            return
        if relative in _load_journal_paths(context.journal_path):
            context.seen_paths.add(relative)
            return
        if not _capture_original_path(context, relative):
            raise RuntimeError(f"Cannot safely snapshot transaction path before mutation: {relative}")
        context.seen_paths.add(relative)
        with context.journal_path.open("a", encoding="utf-8") as journal:
            backup = _safe_backup_path(context.backup_root, relative)
            if backup is None:
                raise ValidationError(f"Unsafe transaction backup: {relative}")
            journal.write(
                json.dumps(
                    {"event": event, "path": relative, "original": list(_path_fingerprint(backup))}, sort_keys=True
                )
                + "\n"
            )
            journal.flush()
            os.fsync(journal.fileno())


def _append_journal_tree(
    context: _TransactionJournalContext,
    root_raw: Any,
    event: str,
    dir_fd: Any = None,
) -> None:
    root = _audit_absolute_path(root_raw, dir_fd)
    _append_journal_path(context, root_raw, event, dir_fd)
    if root is None:
        return
    try:
        root.relative_to(context.project_root)
    except ValueError:
        return
    if not root.is_dir() or root.is_symlink():
        return
    try:
        descendants = list(root.rglob("*"))
    except OSError:
        return
    for child in descendants:
        _append_journal_path(context, child, f"{event}:descendant")


def _append_rename_tree(
    context: _TransactionJournalContext,
    source_raw: Any,
    destination_raw: Any,
    source_dir_fd: Any = None,
    destination_dir_fd: Any = None,
) -> None:
    """Journal both sides of a rename, including descendants moved implicitly."""
    _append_journal_path(context, source_raw, "os.rename", source_dir_fd)
    _append_journal_path(context, destination_raw, "os.rename", destination_dir_fd)
    source = _audit_absolute_path(source_raw, source_dir_fd)
    destination = _audit_absolute_path(destination_raw, destination_dir_fd)
    if source is None or destination is None:
        return
    try:
        source.relative_to(context.project_root)
        destination.relative_to(context.project_root)
    except ValueError:
        return
    if not source.is_dir() or source.is_symlink():
        return

    try:
        descendants = list(source.rglob("*"))
    except OSError:
        return
    for child in descendants:
        try:
            suffix = child.relative_to(source)
        except ValueError:
            continue
        _append_journal_path(context, child, "os.rename:descendant")
        _append_journal_path(context, destination / suffix, "os.rename:descendant")


def _open_event_is_write(args: tuple[Any, ...]) -> bool:
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else 0
    if isinstance(mode, str) and any(character in mode for character in "wax+"):
        return True
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    return isinstance(flags, int) and bool(flags & write_flags)


def _assert_link_source_contained(
    context: _TransactionJournalContext,
    event: str,
    args: tuple[Any, ...],
) -> None:
    source_raw = next(iter(args), None)
    destination_raw = next(iter(args[1:]), None)
    if source_raw is None or destination_raw is None:
        return
    third_arg = next(iter(args[2:]), None)
    fourth_arg = next(iter(args[3:]), None)
    destination_dir_fd = fourth_arg if event == "os.link" else third_arg
    destination = _audit_absolute_path(destination_raw, destination_dir_fd)
    if destination is None or not destination.is_relative_to(context.project_root):
        return

    source = Path(os.fsdecode(source_raw))
    if event == "os.symlink" and not source.is_absolute():
        source = destination.parent / source
    else:
        source_dir_fd = third_arg if event == "os.link" else None
        source = _lexical_absolute_path(source, source_dir_fd) or source
    try:
        source.resolve(strict=False).relative_to(context.project_root)
    except (OSError, ValueError):
        raise ValidationError("Project mutation blocked: filesystem links cannot target outside the approved root")


def _transaction_audit_hook(event: str, args: tuple[Any, ...]) -> None:
    context = _ACTIVE_TRANSACTION.get()
    if context is None:
        return

    if event == "subprocess.Popen":
        look_again()
    elif event == "open" and args and _open_event_is_write(args):
        _append_journal_path(context, args[0], event)
    elif event in {"os.remove", "os.rmdir"} and args:
        _append_journal_path(context, args[0], event, args[1] if len(args) > 1 else None)
    elif event in {"os.mkdir", "os.chmod"} and args:
        _append_journal_path(context, args[0], event, args[2] if len(args) > 2 else None)
    elif event == "os.truncate" and args:
        _append_journal_path(context, args[0], event)
    elif event == "os.rename" and len(args) >= 2:
        _append_rename_tree(
            context,
            args[0],
            args[1],
            args[2] if len(args) > 2 else None,
            args[3] if len(args) > 3 else None,
        )
    elif event == "shutil.rmtree" and args:
        _append_journal_tree(context, args[0], event, args[1] if len(args) > 1 else None)
    elif event in {"shutil.copyfile", "shutil.copytree"} and len(args) >= 2:
        _append_journal_path(context, args[1], event)
    elif event in {"os.link", "os.symlink"} and len(args) >= 2:
        _assert_link_source_contained(context, event, args)
        _append_journal_path(context, args[1], event)


def _ensure_transaction_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    with _AUDIT_HOOK_GUARD:
        if _AUDIT_HOOK_INSTALLED:
            return
        sys.addaudithook(_transaction_audit_hook)
        _AUDIT_HOOK_INSTALLED = True


def transaction_subprocess_environment() -> Dict[str, str]:
    """Return child-process journal settings for the active transaction."""
    context = _ACTIVE_TRANSACTION.get()
    if context is None:
        return {}
    return {
        _TRANSACTION_ROOT_ENV: str(context.project_root),
        _TRANSACTION_JOURNAL_ENV: str(context.journal_path),
        _TRANSACTION_BACKUP_ENV: str(context.backup_root),
    }


def transaction_is_active(project_root: str | Path | None = None) -> bool:
    """Trust only a context established while owning the project/participant lock."""
    context = _ACTIVE_TRANSACTION.get()
    return context is not None and (project_root is None or context.project_root == Path(project_root).resolve())


def journaled_gms_cli_command(cli_arguments: List[str]) -> List[str]:
    """Build the Python CLI command that activates the inherited write journal."""
    return [
        sys.executable,
        "-P",
        "-B",
        "-u",
        "-c",
        "from gms_helpers.transactions import run_journaled_cli; run_journaled_cli()",
        *cli_arguments,
    ]


@contextmanager
def inherited_transaction_context() -> Iterator[None]:
    """Activate the parent transaction journal described by the child environment."""
    root_raw = os.environ.get(_TRANSACTION_ROOT_ENV, "").strip()
    journal_raw = os.environ.get(_TRANSACTION_JOURNAL_ENV, "").strip()
    backup_raw = os.environ.get(_TRANSACTION_BACKUP_ENV, "").strip()
    configured = [bool(root_raw), bool(journal_raw), bool(backup_raw)]
    if not any(configured):
        yield
        return
    if not all(configured):
        raise RuntimeError("Inherited transaction environment is incomplete")

    root = Path(root_raw).resolve()
    journal = Path(journal_raw)
    backup = Path(backup_raw)
    recovery_dir = journal.parent
    if (
        recovery_dir.parent != root / ".gms_mcp" / "transactions"
        or not recovery_dir.name.startswith("tx-")
        or journal.name != "writes.jsonl"
        or backup != recovery_dir / "project"
    ):
        raise ValidationError("Inherited transaction journal is outside its approved recovery directory")
    for path in (journal, backup, recovery_dir / "state.json"):
        _assert_plain_infrastructure(root, path)
    # This independent OS lock survives a parent crash because the child owns
    # its descriptor. A new parent must wait until every child finishes writes.
    with _transaction_participant_lock(root, recovery_dir):
        state = json.loads((recovery_dir / "state.json").read_text(encoding="utf-8"))
        if state.get("status") != "active" or state.get("project_root") != str(root):
            raise ValidationError("Inherited transaction is no longer active")
        _load_journal_records(journal)
        _ensure_transaction_audit_hook()
        context = _TransactionJournalContext(root, journal, backup, machine_lock_path=_lock_path())
        token = _ACTIVE_TRANSACTION.set(context)
        try:
            yield
        finally:
            _ACTIVE_TRANSACTION.reset(token)


def run_journaled_cli() -> None:
    """Run the GMS CLI while journaling project writes for its parent transaction."""
    with inherited_transaction_context():
        if not transaction_is_active():
            raise RuntimeError("Journaled CLI requires an active transaction environment")
        from . import gms as gms_module

        try:
            success = gms_module.main()
            raise SystemExit(0 if success else 1)
        except GMSError as exc:
            raise SystemExit(exc.exit_code) from exc


from .project_validation import (
    ProjectValidationResult,
    errors_introduced_by_mutation,
    validate_project_after_mutation,
)

_STRICT_VALIDATION_ENV = "GMS_MCP_STRICT_PROJECT_VALIDATION"
_VALIDATION_BASELINE_FILE = "validation-baseline.json"
_COMPILE_BASELINE_FILE = "compile-baseline.json"
# What `gms run compile` prints when this machine has no GameMaker runtime or licence to compile with.
_TOOLCHAIN_MISSING_MARKERS = (
    "No GameMaker runtime with Igor was found",
    "No GameMaker licence file was found",
    "GameMaker runtime not found",
    "GameMaker license file not found",
)
_LOCATED_COMPILE_ERROR = re.compile(r"^[^\s\[][^:]*\.(?:gml|yy):\d+: ")


class TransactionValidationError(ValidationError):
    """Raised when a project mutation was rolled back after validation failed."""


class CompileVerificationFailed(TransactionValidationError):
    """A mutation was rolled back because the project failed to compile after it.

    ``errors`` are the compiler's error lines. ``baseline_unknown`` means nobody has yet compiled the
    project as it was before the mutation, so the errors may not be the mutation's doing.
    """

    def __init__(self, message: str, *, errors: List[str], baseline_unknown: bool, details: Dict[str, Any]):
        super().__init__(message, details=details)
        self.errors = errors
        self.baseline_unknown = baseline_unknown


def _baseline_cache_file(project_root: Path, filename: str) -> Path:
    return project_root / ".gms_mcp" / "cache" / filename


def _state_json(state: Dict[str, str]) -> str:
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


def _state_digest(state: Dict[str, str] | str) -> str:
    """Names one state of the project, given as such or as its ``_state_json``."""
    text = state if isinstance(state, str) else _state_json(state)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_cached_errors(project_root: Path, filename: str, state: Dict[str, str] | str) -> List[str] | None:
    """The errors recorded for the project in exactly this state, if any."""
    try:
        cached = json.loads(_baseline_cache_file(project_root, filename).read_text(encoding="utf-8"))
        if (
            isinstance(cached, dict)
            and cached.get("state_digest") == _state_digest(state)
            and isinstance(cached.get("errors"), list)
            and all(isinstance(error, str) for error in cached["errors"])
        ):
            return list(cached["errors"])
    except (OSError, ValueError):
        pass
    return None


def _store_cached_errors(project_root: Path, filename: str, state: Dict[str, str], errors: List[str]) -> None:
    cache_path = _baseline_cache_file(project_root, filename)
    try:
        _assert_plain_infrastructure(project_root, cache_path.parent)
        _assert_plain_infrastructure(project_root, cache_path)
        ensure_state_directory(cache_path.parent)
        temporary = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps({"state_digest": _state_digest(state), "errors": errors}, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary, cache_path)
    except (OSError, ValidationError):
        # The cache only saves time; a failure to write it must never fail a commit.
        pass


def record_compile_baseline(project_root: str | Path) -> List[str]:
    """Compile the project as it stands and record its errors for the next mutation's verification.

    Returns the compiler's error lines (empty when it compiles). Files the compile writes are restored.
    """
    root = Path(project_root).resolve()
    tx = GameMakerProjectTransaction(root, "compile-baseline")
    tx.begin()
    try:
        verification = compile_verify_project(root)
        tx.capture_mutation_state()
        tx.rollback()
    finally:
        tx.cleanup()
    errors = [] if verification.get("ok") else list(verification.get("error_lines") or [])
    if verification.get("ok") or errors:
        _store_cached_errors(root, _COMPILE_BASELINE_FILE, _snapshot_state(root), errors)
    return errors


def explain_compile_failure(error: CompileVerificationFailed, baseline: List[str]) -> TransactionValidationError:
    """The failure to report once the project's own compile errors are known."""
    introduced = [line for line in error.errors if line not in set(baseline)]
    message = "Compile verification failed after mutation; changes were rolled back."
    if introduced:
        message += " Errors this change introduced: " + "; ".join(introduced[:5])
    return TransactionValidationError(message, details=error.details)


def settle_compile_failure(project_root: str | Path, error: CompileVerificationFailed) -> None:
    """Return when a rolled-back mutation failed only on compile errors the project already had.

    Those errors are then on record, so running the same mutation again keeps it. Otherwise this
    raises the failure, naming the errors the mutation introduced.
    """
    if not error.baseline_unknown:
        raise error
    baseline = record_compile_baseline(project_root)
    if not (error.errors and set(error.errors) <= set(baseline)):
        raise explain_compile_failure(error, baseline)


def _compile_error_files(errors: List[str]) -> set[str]:
    """Project-relative files named by located compiler errors ("scripts/foo/foo.gml:12: ...")."""
    files = set()
    for line in errors:
        if _LOCATED_COMPILE_ERROR.match(line):
            files.add(line.split(":", 1)[0].replace("\\", "/"))
    return files


def _compile_error_lines(text: str, exit_code: int, timed_out: bool) -> List[str]:
    """The compiler's error lines in a compile log, for comparing two compiles of one project.

    A failure that printed none (a crash, a timeout, a compiler that cannot start) is described by
    how it ended, so a project that already failed that way can be recognised.
    """
    from .snapshot_build import classify_build_log

    errors, _warnings, _packaging = classify_build_log(text)
    located = [line.strip() for line in text.splitlines() if _LOCATED_COMPILE_ERROR.match(line.strip())]
    lines = sorted({*errors, *located})
    if lines:
        return lines
    return ["compile timed out" if timed_out else f"compile exited with code {exit_code}"]


def _is_ignored_path(path: Path) -> bool:
    # Verification bookkeeping is part of the mutation, unlike locks/caches.
    if path.parent == Path(".gms_mcp") and any(
        filename in path.name for filename in ("verification_state.json", "runtime.json", "edit_history.json")
    ):
        return False
    # Only project-root infrastructure is excluded. An asset named "output"
    # (scripts/output/output.yy) must not silently escape rollback coverage.
    return bool(path.parts) and (
        path.parts[0] in _IGNORED_DIR_NAMES or (len(path.parts) == 1 and path.name in _IGNORED_FILE_NAMES)
    )


_TRACKED_STATE_FILE_MARKERS = ("verification_state.json", "runtime.json", "edit_history.json")


_IGNORED_AT_ROOT = frozenset(_IGNORED_DIR_NAMES | _IGNORED_FILE_NAMES)


def _bookkeeping_entries(root_text: str) -> Iterable[Tuple[str, str, os.stat_result]]:
    """The verification bookkeeping in .gms_mcp, which is part of the mutation, unlike locks and caches."""
    try:
        with os.scandir(os.path.join(root_text, ".gms_mcp")) as scan:
            entries = [entry for entry in scan if any(marker in entry.name for marker in _TRACKED_STATE_FILE_MARKERS)]
    except OSError:
        return
    for entry in entries:
        try:
            yield f".gms_mcp/{entry.name}", entry.path, os.lstat(entry.path)
        except OSError:
            continue


def _iter_project_entries(project_root: Path) -> Iterable[Tuple[str, str, os.stat_result]]:
    """Yield (project-relative posix path, full path, lstat) for everything a mutation could change.

    One directory listing and one lstat per entry. A transaction takes this snapshot several
    times, and on a project of tens of thousands of files building a ``Path`` for every entry and
    asking it three separate questions cost more than the mutation being protected.
    """
    # A shared lock directory (GMS_MCP_LOCK_DIR) may sit inside the project; its owner records
    # change whenever anyone takes a lock, which is coordination, never part of a mutation.
    configured_locks = os.environ.get("GMS_MCP_LOCK_DIR", "").strip()
    lock_directory = Path(configured_locks).expanduser().resolve(strict=False) if configured_locks else None
    root_text = os.fspath(project_root)
    if lock_directory is None:
        known = project_tree_entries(project_root, _IGNORED_AT_ROOT)
        if known is not None:
            yield from known
            yield from _bookkeeping_entries(root_text)
            return
    pending: List[Tuple[str, str]] = [(root_text, "")]
    while pending:
        directory, prefix = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = list(scan)
        except OSError:
            continue
        for entry in entries:
            relative = f"{prefix}{entry.name}"
            if not prefix:
                if entry.name == ".gms_mcp":
                    yield from _bookkeeping_entries(root_text)
                    continue
                # Only project-root infrastructure is excluded. An asset named "output"
                # (scripts/output/output.yy) must not silently escape rollback coverage.
                if entry.name in _IGNORED_DIR_NAMES or entry.name in _IGNORED_FILE_NAMES:
                    continue
            if lock_directory is not None:
                entry_path = Path(entry.path)
                if entry_path == lock_directory or entry_path.is_relative_to(lock_directory):
                    continue
            try:
                stat_result = os.lstat(entry.path)
            except OSError:
                continue
            yield relative, entry.path, stat_result
            if stat.S_ISDIR(stat_result.st_mode):
                pending.append((entry.path, f"{relative}/"))


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _entry_state(full_path: str | Path, stat_result: os.stat_result) -> str:
    """One entry of a metadata manifest, as compact JSON."""
    mode = stat_result.st_mode
    if stat.S_ISREG(mode):
        # Written as json.dumps writes it, without calling it for each of tens of thousands of files.
        return f'["file",{mode},{stat_result.st_size},{stat_result.st_mtime_ns},{stat_result.st_ctime_ns}]'
    fingerprint: tuple[Any, ...]
    if stat.S_ISLNK(mode):
        fingerprint = ("symlink", os.readlink(full_path), mode, stat_result.st_ctime_ns)
    elif stat.S_ISDIR(mode):
        # Directory timestamps change when children change.  Type and
        # mode still detect creation, deletion, replacement, and chmod.
        fingerprint = ("directory", mode)
    else:
        fingerprint = ("other", mode, stat_result.st_ctime_ns)
    return json.dumps(fingerprint, separators=(",", ":"), ensure_ascii=True)


def _snapshot_state(project_root: Path) -> Dict[str, str]:
    """Build a metadata manifest without copying or reading every project file."""
    state: Dict[str, str] = {}
    for relative, full_path, stat_result in _iter_project_entries(project_root):
        try:
            state[relative] = _entry_state(full_path, stat_result)
        except OSError:
            continue
    return state


def _refreshed_state(project_root: Path, state: Dict[str, str], paths: Iterable[str]) -> Dict[str, str]:
    """``state`` with the entries for ``paths`` and their folders looked at again."""
    refreshed = dict(state)
    wanted = {parent.as_posix() for path in paths for parent in (Path(path), *Path(path).parents)} - {"."}
    for relative in wanted:
        parts = relative.split("/")
        if parts[0] == ".gms_mcp":
            # Only the verification bookkeeping is part of a manifest; see _iter_project_entries.
            if len(parts) != 2 or not any(marker in parts[1] for marker in _TRACKED_STATE_FILE_MARKERS):
                continue
        elif parts[0] in _IGNORED_DIR_NAMES or parts[0] in _IGNORED_FILE_NAMES:
            continue
        refreshed.pop(relative, None)
        full_path = project_root / relative
        try:
            refreshed[relative] = _entry_state(full_path, os.lstat(full_path))
        except OSError:
            continue
    return refreshed


def _path_exists(path: Path) -> bool:
    return os.path.lexists(path)


def _fsync_directory(path: Path) -> None:
    """Make journal creation/renames durable as well as their file contents."""
    if os.name == "nt":
        return  # Windows does not expose POSIX directory fsync.
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    """Flush existing bytes without truncation, using Windows-required write access."""
    # CPython's Windows fsync uses _commit/FlushFileBuffers. A read-only
    # descriptor cannot flush there; POSIX still permits read-only descriptors.
    with path.open("r+b" if sys.platform == "win32" else "rb") as stream:
        os.fsync(stream.fileno())


def _assert_plain_infrastructure(project_root: Path, path: Path) -> None:
    """Never follow links for locks, journals, state or backup directories."""
    relative = path.relative_to(project_root)
    candidate = project_root
    for part in relative.parts:
        candidate /= part
        if candidate.is_symlink() or candidate.resolve(strict=False) != candidate:
            raise ValidationError(f"Unsafe transaction infrastructure: {candidate}")
        if candidate.exists() and candidate.is_file() and candidate.stat().st_nlink != 1:
            raise ValidationError(f"Unsafe linked transaction infrastructure: {candidate}")


@contextmanager
def _transaction_participant_lock(project_root: Path, recovery_dir: Path) -> Iterator[None]:
    lock_path = recovery_dir / "participants.lock"
    _assert_plain_infrastructure(project_root, lock_path)
    lock = _ProjectMutationLock(project_root, "transaction-participant")
    lock._lock_file = lock_path.open("a+", encoding="utf-8")
    try:
        if not lock._acquire_os_lock(lock._lock_file, deadline=time.monotonic() + lock.timeout_seconds):
            raise lock._timeout_error(lock_path, None)
        lock._acquired = True
        yield
    finally:
        lock.release()


def _path_fingerprint(path: Path) -> tuple[Any, ...]:
    """Fingerprint one path without following symlinks."""
    try:
        if not _path_exists(path):
            return ("absent",)
        stat_result = path.lstat()
        metadata = (stat_result.st_mode, stat_result.st_size, stat_result.st_mtime_ns)
        if path.is_symlink():
            return ("symlink", os.readlink(path), *metadata)
        if path.is_dir():
            return ("directory", stat_result.st_mode)
        if path.is_file():
            return ("file", _hash_file(path), *metadata)
        return ("other", *metadata)
    except FileNotFoundError:
        return ("absent",)
    except OSError as exc:
        return ("unavailable", type(exc).__name__, str(exc))


def _load_journal_records(journal_path: Path | None) -> list[dict[str, Any]]:
    if journal_path is None or not journal_path.exists():
        return []
    if journal_path.is_symlink() or not journal_path.is_file() or journal_path.stat().st_nlink != 1:
        raise ValidationError("Unsafe transaction journal")
    records = []
    for line in journal_path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValidationError("Transaction journal is incomplete or corrupt") from exc
        if not isinstance(record, dict) or not _valid_relative_path(record.get("path")):
            raise ValidationError("Unsafe transaction journal path")
        if not isinstance(record.get("event"), str):
            raise ValidationError("Transaction journal event is missing")
        fingerprint_key = "fingerprint" if record["event"] == "owned" else "original"
        fingerprint = record.get(fingerprint_key)
        if (
            not isinstance(fingerprint, list)
            or not fingerprint
            or fingerprint[0] not in {"absent", "file", "directory", "symlink", "other"}
        ):
            raise ValidationError("Transaction journal fingerprint is missing or corrupt")
        records.append(record)
    return records


def _load_journal_paths(journal_path: Path | None) -> set[str]:
    return {record["path"] for record in _load_journal_records(journal_path)}


def _load_journal_owned_states(journal_path: Path | None) -> Dict[str, tuple[Any, ...]]:
    owned: Dict[str, tuple[Any, ...]] = {}
    for record in _load_journal_records(journal_path):
        if record["event"] == "owned":
            owned[record["path"]] = tuple(record["fingerprint"])
    return owned


def mark_transaction_path_owned(path: str | Path, *, expected_fingerprint: tuple[Any, ...] | None = None) -> None:
    """Record the exact post-mutation state produced by transaction code."""
    context = _ACTIVE_TRANSACTION.get()
    if context is None:
        return
    relative = _journal_relative_path(context, path)
    if relative is None:
        return
    target = _safe_relative_path(context.project_root, relative)
    if target is None:
        return
    fingerprint = expected_fingerprint if expected_fingerprint is not None else _path_fingerprint(target)
    with _JOURNAL_WRITE_GUARD:
        with context.journal_path.open("a", encoding="utf-8") as journal:
            journal.write(
                json.dumps(
                    {"event": "owned", "path": relative, "fingerprint": list(fingerprint)},
                    sort_keys=True,
                )
                + "\n"
            )
            journal.flush()
            os.fsync(journal.fileno())


def mark_transaction_tree_owned(path: str | Path, *, expected_states: Dict[str, tuple[Any, ...]] | None = None) -> None:
    """Record every already-journaled path at or below a mutated tree."""
    context = _ACTIVE_TRANSACTION.get()
    if context is None:
        return
    relative_root = _journal_relative_path(context, path)
    if relative_root is None:
        return
    for relative in sorted(_load_journal_paths(context.journal_path)):
        if relative == relative_root or relative.startswith(f"{relative_root}/"):
            suffix = relative[len(relative_root) :].lstrip("/") or "."
            expected = expected_states.get(suffix, ("absent",)) if expected_states is not None else None
            mark_transaction_path_owned(context.project_root / relative, expected_fingerprint=expected)


def _tree_output_fingerprints(path: Path, *, follow_links: bool = False) -> Dict[str, tuple[Any, ...]]:
    """Predict a tree operation's output before any destination can be edited."""
    states = {}

    def visit(source: Path, suffix: str, ancestors: set[tuple[int, int]]) -> None:
        physical = source.resolve() if follow_links else source
        fingerprint = _path_fingerprint(physical)
        states[suffix] = fingerprint
        if fingerprint[0] != "directory":
            return
        stat_result = physical.stat()
        identity = (stat_result.st_dev, stat_result.st_ino)
        if identity in ancestors:
            raise ValidationError("Cannot transactionally copy a cyclic filesystem tree")
        for child in source.iterdir():
            child_suffix = child.name if suffix == "." else f"{suffix}/{child.name}"
            visit(child, child_suffix, ancestors | {identity})

    visit(path, ".", set())
    return states


def transactional_copy2(source: str | Path, destination: str | Path, **kwargs: Any) -> str:
    """Copy one file and record the destination's exact transaction-owned state."""
    source_path = Path(source)
    destination_path = Path(destination)
    if destination_path.is_dir():
        destination_path /= source_path.name
    if kwargs.get("follow_symlinks", True):
        source_path = source_path.resolve()
    if source_path.resolve() == destination_path.resolve():
        raise shutil.SameFileError(source, destination, "Source and destination are the same file")
    expected = _path_fingerprint(source_path)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination_path.name}.copy-", dir=destination_path.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary, **kwargs)
        mark_transaction_path_owned(temporary, expected_fingerprint=expected)
        transactional_replace(temporary, destination_path, expected_fingerprint=expected)
        return str(destination_path)
    finally:
        if temporary.exists() or temporary.is_symlink():
            transactional_unlink(temporary)


def transactional_copytree(source: str | Path, destination: str | Path, **kwargs: Any) -> str:
    """Copy a tree and record every resulting destination path as transaction-owned."""
    expected = _tree_output_fingerprints(Path(source), follow_links=not kwargs.get("symlinks", False))
    kwargs.setdefault("copy_function", transactional_copy2)
    try:
        copied = shutil.copytree(source, destination, **kwargs)
    finally:
        # A tree copy may fail after producing several complete files/directories.
        # The known source outputs remain safe ownership proof for those paths.
        mark_transaction_tree_owned(destination, expected_states=expected)
    return str(copied)


def transactional_unlink(path: str | Path, *, missing_ok: bool = False) -> None:
    """Unlink one path and record its resulting absence as transaction-owned."""
    target = Path(path)
    target.unlink(missing_ok=missing_ok)
    mark_transaction_path_owned(target, expected_fingerprint=("absent",))


def transactional_rmdir(path: str | Path) -> None:
    """Remove an empty directory and record its resulting absence."""
    target = Path(path)
    target.rmdir()
    mark_transaction_path_owned(target, expected_fingerprint=("absent",))


def transactional_rmtree(path: str | Path, **kwargs: Any) -> None:
    """Remove a tree and record every deleted path as transaction-owned."""
    target = Path(path)
    if kwargs.get("ignore_errors") or kwargs.get("onerror") or kwargs.get("onexc"):
        raise ValueError("Transactional deletion cannot suppress cleanup failures")
    # Use individually journaled removals: a partial deletion must retain
    # ownership evidence for each successful removal, even if the next fails.
    for child in list(target.iterdir()):
        if child.is_dir() and not child.is_symlink():
            transactional_rmtree(child, **kwargs)
        else:
            transactional_unlink(child)
    transactional_rmdir(target)


def transactional_rename(source: str | Path, destination: str | Path) -> Path:
    """Rename a path and record both source and destination trees."""
    source_path = Path(source)
    destination_path = Path(destination)
    expected = _tree_output_fingerprints(source_path)
    renamed = source_path.rename(destination_path)
    mark_transaction_tree_owned(source_path, expected_states={})
    mark_transaction_tree_owned(destination_path, expected_states=expected)
    return renamed


_WINDOWS = os.name == "nt"


def transactional_replace(
    source: str | Path, destination: str | Path, *, expected_fingerprint: tuple[Any, ...] | None = None
) -> Path:
    """Atomically replace a path and record both resulting path states."""
    source_path = Path(source)
    destination_path = Path(destination)
    expected = _path_fingerprint(source_path) if expected_fingerprint is None else expected_fingerprint
    if _path_fingerprint(source_path) != expected:
        raise ValidationError("Replacement source changed before its transaction-owned output could be written")
    deadline = time.monotonic() + 0.5
    while True:
        try:
            replaced = source_path.replace(destination_path)
            break
        except PermissionError:
            # Windows refuses to replace a file while the IDE or antivirus briefly reads it.
            if not _WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
            if _path_fingerprint(source_path) != expected:
                raise ValidationError("Replacement source changed before its transaction-owned output could be written")
    mark_transaction_path_owned(source_path, expected_fingerprint=("absent",))
    mark_transaction_path_owned(destination_path, expected_fingerprint=expected)
    return replaced


def _valid_relative_path(relative_path: Any) -> bool:
    if not isinstance(relative_path, str):
        return False
    # A Windows root without a drive (e.g. /tmp/outside) is not "absolute"
    # according to pathlib, but joining it still discards the project root.
    # Reject roots and drives in both flavours before any filesystem access.
    posix_relative = PurePosixPath(relative_path)
    windows_relative = PureWindowsPath(relative_path)
    if posix_relative.root or windows_relative.root or windows_relative.drive:
        return False
    relative = Path(relative_path)
    return bool(relative_path) and (
        relative_path == relative.as_posix()
        and relative_path != "."
        and not relative.is_absolute()
        and "\\" not in relative_path
        and "\x00" not in relative_path
        and ".." not in relative.parts
        and not _is_ignored_path(relative)
    )


def _safe_backup_path(backup_root: Path, relative_path: str) -> Path | None:
    if not _valid_relative_path(relative_path):
        return None
    candidate = backup_root / relative_path
    # Parents must remain at their original lexical locations. Following an
    # attacker-replaced internal symlink is as unsafe as leaving the root.
    if backup_root.is_symlink() or candidate.parent.resolve() != candidate.parent:
        return None
    return candidate


def _capture_original_path(context: _TransactionJournalContext, relative: str) -> bool:
    """Lazily copy one path before its first transaction write."""
    source = _safe_relative_path(context.project_root, relative)
    backup = _safe_backup_path(context.backup_root, relative)
    if source is None or backup is None:
        return False
    try:
        initial_source = _path_fingerprint(source)
        if not _path_exists(source):
            return True
        backup.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            backup.symlink_to(os.readlink(source))
        elif source.is_dir():
            backup.mkdir(exist_ok=True)
            shutil.copystat(source, backup, follow_symlinks=False)
        elif source.is_file():
            shutil.copy2(source, backup, follow_symlinks=False)
            _fsync_file(backup)
        else:
            return False
        if _path_fingerprint(source) != initial_source:
            return False  # The snapshot raced an external editor's save.
        for directory in (backup.parent, *backup.parent.parents):
            _fsync_directory(directory)
            if directory == context.backup_root:
                break
        return True
    except OSError:
        return False


def _restore_file_atomically(backup_path: Path, target_path: Path, expected: tuple[Any, ...]) -> bool:
    """Restore one file/symlink only if its live fingerprint still matches the plan."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{target_path.name}.rollback-", dir=str(target_path.parent))
    os.close(fd)
    temporary_path = Path(temporary_name)
    try:
        if backup_path.is_symlink():
            temporary_path.unlink()
            temporary_path.symlink_to(os.readlink(backup_path))
        else:
            shutil.copy2(backup_path, temporary_path, follow_symlinks=False)
            _fsync_file(temporary_path)
        if _path_fingerprint(target_path) != expected:
            return False
        os.replace(temporary_path, target_path)
        _fsync_directory(target_path.parent)
        return True
    finally:
        if _path_exists(temporary_path):
            temporary_path.unlink()


def _rollback_entry_matches(backup_path: Path, target_path: Path) -> bool:
    """Verify rollback content without rejecting harmless directory timestamp changes."""
    if not _path_exists(backup_path):
        return not _path_exists(target_path)
    if backup_path.is_symlink():
        return target_path.is_symlink() and os.readlink(target_path) == os.readlink(backup_path)
    if backup_path.is_dir():
        return (
            target_path.is_dir()
            and not target_path.is_symlink()
            and target_path.stat().st_mode == backup_path.stat().st_mode
        )
    if backup_path.is_file():
        return (
            target_path.is_file()
            and not target_path.is_symlink()
            and _hash_file(target_path) == _hash_file(backup_path)
        )
    return _path_fingerprint(target_path)[0] == _path_fingerprint(backup_path)[0]


def _summarize_changes(
    before: Dict[str, str], after: Dict[str, str], among: Iterable[str] | None = None
) -> Dict[str, Any]:
    """What differs between two states, which can only be ``among`` these paths when they are given."""
    before_keys = set(before) if among is None else {path for path in among if path in before}
    after_keys = set(after) if among is None else {path for path in among if path in after}
    created = sorted(after_keys - before_keys)
    deleted = sorted(before_keys - after_keys)
    modified = sorted(path for path in before_keys & after_keys if before[path] != after[path])
    return {
        "created_count": len(created),
        "modified_count": len(modified),
        "deleted_count": len(deleted),
        "changed_count": len(created) + len(modified) + len(deleted),
        "created": created,
        "modified": modified,
        "deleted": deleted,
    }


def _changed_project_paths(before: Dict[str, str], after: Dict[str, str]) -> set[str]:
    before_keys = set(before)
    after_keys = set(after)
    return (before_keys ^ after_keys) | {path for path in before_keys & after_keys if before[path] != after[path]}


def _safe_relative_path(project_root: Path, relative_path: str) -> Path | None:
    try:
        relative = Path(relative_path)
        if not _valid_relative_path(relative_path):
            return None
        raw_candidate = project_root / relative
        candidate = raw_candidate.parent.resolve(strict=False) / raw_candidate.name
        candidate.relative_to(project_root.resolve())
        if candidate != raw_candidate:
            return None
        return candidate
    except (OSError, ValueError):
        return None


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_bool(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def should_compile_verify_after_mutation() -> bool:
    mode = os.environ.get("GMS_MCP_POST_MUTATION_VERIFY", "").strip().lower()
    return mode in {"1", "true", "yes", "on", "compile", "ide"} or _env_truthy("GMS_MCP_VERIFY_COMPILE_AFTER_MUTATION")


def _compile_stage_succeeded(stdout: str) -> bool:
    compile_finished = "Final Compile finished" in stdout and "Saving IFF file" in stdout
    return compile_finished and ("Igor complete." in stdout or "Stats : GMA" in stdout)


_ACCESS_VIOLATION_SIGNATURE = "System.AccessViolationException"


def _descendant_pids(root_pid: int) -> set[int]:
    """Every live descendant of ``root_pid`` (POSIX), found through the parent links in ``ps``."""
    try:
        listing = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return set()
    children: Dict[int, set[int]] = {}
    for line in listing.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, set()).add(pid)
    found: set[int] = set()
    pending = [root_pid]
    while pending:
        for child in children.get(pending.pop(), set()):
            if child not in found and child != os.getpid():
                found.add(child)
                pending.append(child)
    return found


def _terminate_verification_child(process: subprocess.Popen) -> Dict[str, Any]:
    """Stop a timed-out verification child and everything it started, and nothing else.

    The child runs in its own session/process group, so the group holds exactly the helpers it
    spawned (Igor inherits it). Descendants that moved to a session of their own are found
    through their parent links. A process that merely mentions the project on its command line
    (an editor, the user's ``tail -F`` of a log) is never touched.
    """
    terminated: List[int] = []
    failed: List[int] = []
    if os.name == "nt":
        try:
            completed = subprocess.run(
                [windows_system_executable("taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            (terminated if completed.returncode == 0 else failed).append(process.pid)
        except (OSError, subprocess.SubprocessError):
            failed.append(process.pid)
        if process.poll() is None:
            process.kill()
        return {"process_group": process.pid, "terminated_pids": terminated, "failed_pids": failed}

    group = process.pid
    escaped = _descendant_pids(group)

    def signal_all(signal_number: int) -> None:
        try:
            os.killpg(group, signal_number)
        except ProcessLookupError:
            pass
        except OSError:
            if group not in failed:
                failed.append(group)
        for pid in sorted(escaped, reverse=True):
            try:
                os.kill(pid, signal_number)
            except ProcessLookupError:
                pass
            except OSError:
                if pid not in failed:
                    failed.append(pid)

    signal_all(signal.SIGTERM)
    terminated.extend(sorted({group, *escaped}))
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    # Whatever is left of the group (and the escaped descendants) is force-killed.
    signal_all(getattr(signal, "SIGKILL", signal.SIGTERM))
    return {"process_group": group, "terminated_pids": terminated, "failed_pids": failed}


def _run_compile_verification_child(
    cmd: List[str], *, cwd: Path, env: Dict[str, str], timeout_seconds: float
) -> tuple[subprocess.CompletedProcess, Dict[str, Any] | None]:
    """Run the verification compile in its own process group; on timeout stop only that group.

    Returns the completed process (exit code -9 after a timeout) and the timeout cleanup report
    (None when the child finished in time).
    """
    isolation: Dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **isolation,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr), None
    except subprocess.TimeoutExpired:
        cleanup = _terminate_verification_child(process)
    except BaseException:
        _terminate_verification_child(process)
        process.communicate()
        raise
    try:
        stdout, stderr = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        # A killed helper's orphan still holds the pipes; give up on the remaining output.
        process.kill()
        stdout, stderr = "", ""
    return subprocess.CompletedProcess(cmd, -9, stdout or "", stderr or ""), cleanup


def _compile_verify_attempt_limit() -> int:
    raw = os.environ.get("GMS_MCP_POST_MUTATION_VERIFY_INFRA_ATTEMPTS", "3").strip()
    try:
        return min(3, max(1, int(raw)))
    except ValueError:
        return 3


def compile_verify_project(
    project_root: str | Path,
    *,
    platform: str | None = None,
    runtime: str | None = None,
    timeout_seconds: int | None = None,
) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    with GameMakerMachineLock("compile-verify", root) as machine_lock:
        return _compile_verify_project_locked(
            root,
            platform=platform,
            runtime=runtime,
            timeout_seconds=timeout_seconds,
            machine_lock=machine_lock,
        )


def _compile_verify_project_locked(
    root: Path,
    *,
    platform: str | None,
    runtime: str | None,
    timeout_seconds: int | None,
    machine_lock: GameMakerMachineLock,
) -> Dict[str, Any]:
    if timeout_seconds is None:
        timeout_raw = os.environ.get("GMS_MCP_POST_MUTATION_VERIFY_TIMEOUT_SECONDS", "1800").strip()
        try:
            timeout_seconds = max(1, int(timeout_raw))
        except ValueError:
            timeout_seconds = 1800

    from .runner_support.targets import project_runtime

    selected_platform = (platform or os.environ.get("GMS_MCP_POST_MUTATION_PLATFORM", "")).strip()
    if not selected_platform:
        from .runner import detect_default_target_platform

        selected_platform = detect_default_target_platform()
    selected_runtime = project_runtime(
        root, selected_platform, (runtime or os.environ.get("GMS_MCP_POST_MUTATION_RUNTIME", "")).strip() or None
    )

    cli_arguments = [
        "--project-root",
        str(root),
        "run",
        "compile",
        "--platform",
        selected_platform,
        "--runtime",
        selected_runtime,
    ]
    transaction_env = transaction_subprocess_environment()
    cmd = (
        journaled_gms_cli_command(cli_arguments)
        if transaction_env
        else [sys.executable, "-P", "-B", "-u", "-m", "gms_helpers.gms", *cli_arguments]
    )
    from gms_mcp.telemetry import SUPPRESS_CLI_TELEMETRY_ENV_VAR

    child_env = os.environ.copy()
    child_env.update(transaction_env)
    # The mutation's own event records this check's outcome; as a CLI event of its own it counted an
    # accepted check (code compiled, packaging failed) as a failed `run.compile` nobody had called.
    child_env[SUPPRESS_CLI_TELEMETRY_ENV_VAR] = "1"
    attempt_limit = _compile_verify_attempt_limit()
    attempts: List[Dict[str, Any]] = []
    retried_infrastructure_failure = False
    started = time.monotonic()
    for attempt_number in range(1, attempt_limit + 1):
        attempt_started = time.monotonic()
        attempt_env = child_env.copy()
        attempt_env.update(machine_lock.delegation_environment("compile"))
        completed, cleanup = _run_compile_verification_child(
            cmd, cwd=root, env=attempt_env, timeout_seconds=timeout_seconds
        )
        timed_out = cleanup is not None
        timeout_cleanup: Dict[str, Any] = cleanup or {"terminated_pids": [], "failed_pids": []}
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        compile_stage_ok = _compile_stage_succeeded(stdout)
        access_violation = _ACCESS_VIOLATION_SIGNATURE in stdout or _ACCESS_VIOLATION_SIGNATURE in stderr
        retryable_infrastructure_failure = (
            not timed_out and completed.returncode != 0 and access_violation and not compile_stage_ok
        )
        accepted_compile_stage_success = (
            completed.returncode != 0
            and compile_stage_ok
            and selected_runtime != "YYC"  # Its C++ build comes after that stage.
            and _env_bool("GMS_MCP_POST_MUTATION_ACCEPT_COMPILE_STAGE_SUCCESS", default=True)
        )
        ok = completed.returncode == 0 or accepted_compile_stage_success
        attempts.append(
            {
                "attempt": attempt_number,
                "exit_code": completed.returncode,
                "compile_stage_ok": compile_stage_ok,
                "access_violation": access_violation,
                "timed_out": timed_out,
                "timeout_cleanup": timeout_cleanup,
                "retryable_infrastructure_failure": retryable_infrastructure_failure,
                "elapsed_seconds": time.monotonic() - attempt_started,
            }
        )
        if ok or not retryable_infrastructure_failure or attempt_number >= attempt_limit:
            break
        retried_infrastructure_failure = True

    elapsed = time.monotonic() - started
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    return {
        "ok": ok,
        "toolchain_missing": not ok and any(marker in output for marker in _TOOLCHAIN_MISSING_MARKERS),
        "error_lines": [] if ok else _compile_error_lines(output, completed.returncode, timed_out),
        "mode": "compile",
        "platform": selected_platform,
        "runtime": selected_runtime,
        "exit_code": completed.returncode,
        "compile_stage_ok": compile_stage_ok,
        "accepted_compile_stage_success": accepted_compile_stage_success,
        "post_compile_exit_failure": completed.returncode != 0 and compile_stage_ok,
        "timed_out": timed_out,
        "timeout_cleanup": timeout_cleanup,
        "elapsed_seconds": elapsed,
        "attempt_count": len(attempts),
        "attempt_limit": attempt_limit,
        "retried_infrastructure_failure": retried_infrastructure_failure,
        "attempts": attempts,
        "stdout_tail": "\n".join((completed.stdout or "").splitlines()[-80:]),
        "stderr_tail": "\n".join((completed.stderr or "").splitlines()[-80:]),
    }


def _compile_verification(project_root: Path) -> Dict[str, Any]:
    return compile_verify_project(project_root)


def _directory_identity(path: Path) -> list[int] | None:
    """(device, inode) of a directory: survives a rename or move within one volume, unlike its path."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return [info.st_dev, info.st_ino]


def _write_state_file(recovery_dir: Path, payload: Dict[str, Any], *, before_state: str | None = None) -> None:
    """Replace the transaction's record. ``before_state`` is that member of it, already JSON."""
    temporary = recovery_dir / "state.tmp"
    with temporary.open("w", encoding="utf-8") as stream:
        # Encoded in one go: json.dump writes piece by piece, which takes ten times as long.
        text = json.dumps(payload, sort_keys=True)
        stream.write(text if before_state is None else f'{{"before_state":{before_state},{text[1:]}')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, recovery_dir / "state.json")
    _fsync_directory(recovery_dir)


# ----------------------------------------------------------------------
# Concurrent GameMaker IDE detection (best effort, warning only)
# ----------------------------------------------------------------------
_IDE_CHECK_ENV = "GMS_MCP_DETECT_GAMEMAKER_IDE"
_IDE_BLOCK_ENV = "GMS_MCP_BLOCK_WHEN_IDE_OPEN"
_IDE_CHECK_TTL_SECONDS = 10.0
_IDE_CHECK_CACHE: Dict[str, tuple[float, Dict[str, Any] | None]] = {}
_IDE_CHECK_GUARD = threading.Lock()
_MACOS_IDE_EXECUTABLE = re.compile(r"/GameMaker[^/]*\.app/Contents/MacOS/")


def _references_path(command_line: str, path: Path, *, case_insensitive: bool) -> bool:
    haystack = command_line.replace("\\", "/")
    needle = str(path).replace("\\", "/")
    if case_insensitive:
        haystack, needle = haystack.casefold(), needle.casefold()
    return bool(needle) and needle in haystack


def _macos_ide_processes() -> Dict[int, str]:
    listing = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=2)
    processes: Dict[int, str] = {}
    for line in listing.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and _MACOS_IDE_EXECUTABLE.search(parts[1]):
            processes[int(parts[0])] = parts[1]
    return processes


def _macos_processes_with_open_files_under(pids: Iterable[int], root: Path) -> set[int]:
    """PIDs among ``pids`` holding a file under ``root`` open (``lsof``; empty when unavailable)."""
    listing = subprocess.run(
        ["lsof", "-a", "-p", ",".join(str(pid) for pid in pids), "-Fpn"],
        capture_output=True,
        text=True,
        timeout=3,
    )
    prefix = str(root).casefold().rstrip("/") + "/"
    holders: set[int] = set()
    current: int | None = None
    for line in listing.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            current = int(line[1:])
        elif line.startswith("n") and current is not None and line[1:].casefold().startswith(prefix):
            holders.add(current)
    return holders


def _linux_ide_processes() -> Dict[int, str]:
    """GameMaker IDE processes from /proc: an executable whose file name starts with GameMaker."""
    processes: Dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            arguments = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        executable = arguments[0].decode("utf-8", errors="replace") if arguments else ""
        if Path(executable).name.startswith("GameMaker"):
            processes[int(entry.name)] = " ".join(
                argument.decode("utf-8", errors="replace") for argument in arguments if argument
            )
    return processes


def _linux_processes_with_open_files_under(pids: Iterable[int], root: Path) -> set[int]:
    """PIDs among ``pids`` holding a file under ``root`` open (/proc/<pid>/fd; unreadable fds are skipped)."""
    prefix = str(root).rstrip("/") + "/"
    holders: set[int] = set()
    for pid in pids:
        try:
            descriptors = list(Path(f"/proc/{pid}/fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                if os.readlink(descriptor).startswith(prefix):
                    holders.add(pid)
                    break
            except OSError:
                continue
    return holders


def _windows_ide_processes() -> Dict[int, str]:
    listing = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "Get-CimInstance Win32_Process -Filter \"Name LIKE 'GameMaker%.exe'\" | "
                "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    records = json.loads(listing.stdout or "[]")
    if isinstance(records, dict):
        records = [records]
    processes: Dict[int, str] = {}
    for record in records if isinstance(records, list) else []:
        if isinstance(record, dict) and isinstance(record.get("ProcessId"), int):
            processes[record["ProcessId"]] = str(record.get("CommandLine") or "")
    return processes


def _probe_gamemaker_ide(project_root: Path) -> Dict[str, Any] | None:
    if sys.platform == "darwin":
        processes = _macos_ide_processes()
    elif sys.platform.startswith("linux"):
        processes = _linux_ide_processes()
    elif os.name == "nt":
        processes = _windows_ide_processes()
    else:
        return None
    if not processes:
        return None
    case_insensitive = sys.platform == "darwin" or os.name == "nt"
    try:
        from .utils import find_yyp

        yyp_path = find_yyp(project_root)
    except GMSError:
        yyp_path = None
    holders = {
        pid
        for pid, command_line in processes.items()
        if _references_path(command_line, yyp_path or project_root, case_insensitive=case_insensitive)
    }
    if not holders and sys.platform == "darwin":
        try:
            holders = _macos_processes_with_open_files_under(processes, project_root)
        except (OSError, subprocess.SubprocessError):
            holders = set()
    elif not holders and sys.platform.startswith("linux"):
        holders = _linux_processes_with_open_files_under(processes, project_root)
    project_open: bool | None = True if holders else None
    if project_open:
        message = (
            "The GameMaker IDE (pid "
            + ", ".join(str(pid) for pid in sorted(holders))
            + ") has this project open. It does not see these changes until it reloads the project, and "
            "saving from the IDE can overwrite them: close the project in the IDE, or reload it there "
            "before editing."
        )
    else:
        message = (
            "The GameMaker IDE is running (pid "
            + ", ".join(str(pid) for pid in sorted(processes))
            + "). If it has this project open, saving from the IDE can overwrite these changes; reload "
            "the project there before editing."
        )
    return {
        "running": True,
        "project_open": project_open,
        "pids": sorted(holders or processes),
        "message": message,
    }


def detect_gamemaker_ide(project_root: str | Path) -> Dict[str, Any] | None:
    """Best-effort check for a GameMaker IDE that may be editing this project concurrently.

    Returns None when no IDE process is found (or when ``GMS_MCP_DETECT_GAMEMAKER_IDE`` is
    ``0``/``off``); otherwise a dict with ``project_open`` True (the IDE's command line or open
    files name this project) or None (an IDE is running, project unknown) and a ``message``. It
    never raises; results are cached for a few seconds. The transaction warns by default and
    refuses the mutation when ``GMS_MCP_BLOCK_WHEN_IDE_OPEN`` is on and the project is open.
    """
    if not _env_bool(_IDE_CHECK_ENV, default=True):
        return None
    root = Path(project_root).resolve()
    key = os.path.normcase(str(root))
    now = time.monotonic()
    with _IDE_CHECK_GUARD:
        cached = _IDE_CHECK_CACHE.get(key)
        if cached is not None and now - cached[0] < _IDE_CHECK_TTL_SECONDS:
            return cached[1]
    try:
        result = _probe_gamemaker_ide(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        result = None
    with _IDE_CHECK_GUARD:
        _IDE_CHECK_CACHE[key] = (now, result)
    return result


class GameMakerProjectTransaction:
    """Serialize a project mutation and journal its writes for selective rollback."""

    def __init__(self, project_root: str | Path, tool_name: str):
        self.project_root = Path(project_root).resolve()
        self.tool_name = tool_name
        self._tmp_dir: Path | None = None
        self._backup_root: Path | None = None
        self._journal_path: Path | None = None
        self._journal_context: _TransactionJournalContext | None = None
        self._context_token: contextvars.Token | None = None
        self._project_lock: _ProjectMutationLock | None = None
        self._before_state: Dict[str, str] = {}
        self._before_json: str | None = None
        self._before_view: ProjectView | None = None
        # The only paths that can differ between the two states, once that is known.
        self._touched: set[str] | None = None
        self._after_state: Dict[str, str] = {}
        self._owned_mutation_state: Dict[str, tuple[Any, ...]] = {}
        self._unproven_owned_paths: set[str] = set()
        self._mutation_state_captured = False
        self.validation: ProjectValidationResult | None = None
        self._baseline_errors: List[str] | None = None
        self.compile_verification: Dict[str, Any] | None = None
        self.rollback_conflicts: List[Dict[str, str]] = []
        self.rollback_complete: bool | None = None
        self._rollback_attempted = False
        self.rolled_back = False
        self.committed = False
        self.bookkeeping: Dict[str, Any] = {}
        self.gamemaker_ide: Dict[str, Any] | None = None
        self.warnings: List[str] = []

    def _persist_status(self, status: str) -> None:
        if self._tmp_dir is None:
            return
        payload = {
            "version": 2,
            "status": status,
            "project_root": str(self.project_root),
            "project_root_identity": _directory_identity(self.project_root),
            "tool": self.tool_name,
        }
        # Only recovery reads the state before the change, and a finished transaction needs none.
        unfinished = status == "active"
        before = (self._before_json or _state_json(self._before_state)) if unfinished else "{}"
        _write_state_file(self._tmp_dir, payload, before_state=before)

    def _look_for_changes(self) -> None:
        """Bring the state after the mutation up to date by looking only where something can differ.

        A name that came or went changed its directory, and every write of the mutation is in the
        journal. An editor saving into an existing file meanwhile is not the mutation's doing; the
        next transaction finds that file changed and judges the project afresh.
        """
        view = current_project_view(self.project_root) if self._before_view is not None else None
        if view is None or self._before_view is None:
            self._after_state, self._touched = _snapshot_state(self.project_root), None
            return
        prefix = len(os.fspath(self.project_root).rstrip("/")) + 1
        touched = {path[prefix:] for path in paths_that_may_differ(self._before_view, view)} - {""}
        touched.update(self._owned_mutation_state)
        touched.update(parent.as_posix() for path in list(touched) for parent in Path(path).parents)
        touched.discard(".")
        self._after_state = _refreshed_state(self.project_root, self._before_state, touched)
        self._touched = touched

    def _recover_interrupted_locked(self) -> bool:
        """Undo what a transaction that never finished left behind; False when there was none."""
        directory = self.project_root / ".gms_mcp" / "transactions"
        _assert_plain_infrastructure(self.project_root, directory)
        if not directory.exists():
            return False
        found = False
        for recovery_dir in sorted(directory.iterdir()):
            if not recovery_dir.is_dir() or recovery_dir.is_symlink():
                raise ValidationError(f"Unsafe transaction recovery entry: {recovery_dir}")
            with _transaction_participant_lock(self.project_root, recovery_dir):
                self._recover_one_locked(recovery_dir)
            # Close the lock handle before deletion (required on Windows).
            # Completed status prevents a queued child from activating writes.
            shutil.rmtree(recovery_dir)
            found = True
        return found

    def _recover_one_locked(self, recovery_dir: Path) -> None:
        state_file = recovery_dir / "state.json"
        for path in (state_file, recovery_dir / "writes.jsonl", recovery_dir / "project"):
            _assert_plain_infrastructure(self.project_root, path)
        if not state_file.exists():
            # A crash during initialization precedes activation and cannot
            # have modified project data. Do not trust an unexplained journal.
            journal = recovery_dir / "writes.jsonl"
            if journal.exists() and journal.stat().st_size:
                raise ValidationError(f"Transaction recovery metadata missing: {recovery_dir}")
            return
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Transaction recovery metadata is corrupt: {recovery_dir}") from exc
        if not isinstance(state, dict):
            raise ValidationError(f"Transaction recovery metadata is corrupt: {recovery_dir}")
        if state.get("project_root") != str(self.project_root):
            state = self._adopt_moved_recovery_locked(recovery_dir, state)
        if state.get("version") != 2 or state.get("status") not in {"active", "committed", "rolled_back"}:
            raise ValidationError(f"Transaction recovery metadata is unsupported: {recovery_dir}")
        if state.get("status") in {"committed", "rolled_back"}:
            return
        recovery = GameMakerProjectTransaction(self.project_root, str(state.get("tool", "recovery")))
        recovery._tmp_dir = recovery_dir
        recovery._backup_root = recovery_dir / "project"
        recovery._journal_path = recovery_dir / "writes.jsonl"
        recovery._before_state = state.get("before_state", {})
        if (
            not recovery._backup_root.is_dir()
            or not recovery._journal_path.is_file()
            or not isinstance(recovery._before_state, dict)
            or any(
                not _valid_relative_path(path) or not isinstance(value, str)
                for path, value in recovery._before_state.items()
            )
        ):
            raise ValidationError(f"Transaction recovery snapshot is invalid: {recovery_dir}")
        recovery.capture_mutation_state()
        if not recovery.rollback():
            raise TransactionValidationError(
                "Interrupted mutation requires recovery; external or unproven changes were preserved.",
                details={"transaction": recovery.to_dict()},
            )

    def _adopt_moved_recovery_locked(self, recovery_dir: Path, state: Dict[str, Any]) -> Dict[str, Any]:
        """Accept a recovery record whose project was moved or renamed since the crash.

        The record lives inside the project, so after ``mv`` it is found under the new path while
        still naming the old one. When the directory is provably the same one (same device and
        inode as recorded), the record is rewritten to the new path and recovery proceeds. Anything
        else (a copy, a move to another volume, a record from before identities were recorded)
        stops with the exact choices instead of failing every later mutation unexplained.
        """
        recorded_root = state.get("project_root")
        recorded_identity = state.get("project_root_identity")
        if recorded_identity is not None and recorded_identity == _directory_identity(self.project_root):
            adopted = {**state, "project_root": str(self.project_root)}
            _write_state_file(recovery_dir, adopted)
            return adopted
        state_file = recovery_dir / "state.json"
        raise ValidationError(
            f"An interrupted mutation recorded in {recovery_dir} was made to {recorded_root!r}, but this "
            f"project is {str(self.project_root)!r} and is not provably the same directory (it was copied, "
            "moved to another volume, or recorded by an older version). Nothing was changed. Choose one: "
            f'(1) to roll that mutation back here, set "project_root" in {state_file} to '
            f"{json.dumps(str(self.project_root))} and retry; (2) to keep the files exactly as they are now, "
            f"delete the directory {recovery_dir} and retry.",
            details={
                "recovery_path": str(recovery_dir),
                "recorded_project_root": recorded_root,
                "project_root": str(self.project_root),
            },
        )

    # ------------------------------------------------------------------
    # Differential validation
    # ------------------------------------------------------------------
    @staticmethod
    def _strict_validation() -> bool:
        """Old behaviour: any validation error blocks, including ones that predate the mutation."""
        return _env_truthy(_STRICT_VALIDATION_ENV)

    def _load_baseline_errors(self) -> List[str]:
        """Return the findings the project already had before this mutation started.

        The result of the previous commit is reused while the project is byte-for-byte
        unchanged; any external edit invalidates it and costs one extra validation.
        """
        self._before_json = _state_json(self._before_state)
        cached = _load_cached_errors(self.project_root, _VALIDATION_BASELINE_FILE, self._before_json)
        if cached is not None:
            return cached
        return list(validate_project_after_mutation(self.project_root).errors)

    def _store_baseline_errors(self, state: Dict[str, str], errors: List[str]) -> None:
        _store_cached_errors(self.project_root, _VALIDATION_BASELINE_FILE, state, errors)

    def _validate_after_mutation(self) -> ProjectValidationResult:
        validation = validate_project_after_mutation(self.project_root)
        if validation.success or self._baseline_errors is None:
            return validation
        introduced, preexisting = errors_introduced_by_mutation(self._baseline_errors, validation.errors)
        validation.errors = introduced
        validation.preexisting_errors = preexisting
        validation.success = not introduced
        return validation

    def _begin_locked(self) -> None:
        from .path_safety import assert_project_tree_contained

        if not self.project_root.exists() or not self.project_root.is_dir():
            raise ValidationError(f"Cannot start transaction; project root not found: {self.project_root}")
        if self._project_lock is not None:
            raise ValidationError("Transaction has already started")
        # Enough to write the lock and journal; the full check follows once the lock is held.
        assert_project_tree_contained(self.project_root, reading=True)
        for path in (
            self.project_root / ".gms_mcp" / "locks" / "project-mutation.lock",
            self.project_root / ".gms_mcp" / "transactions",
        ):
            _assert_plain_infrastructure(self.project_root, path)

        project_lock = _ProjectMutationLock(self.project_root, self.tool_name)
        self._project_lock = project_lock
        try:
            project_lock.acquire()
            # An editor may have replaced a boundary while this process waited.
            look_again()
            assert_project_tree_contained(self.project_root)
            _assert_plain_infrastructure(self.project_root, self.project_root / ".gms_mcp" / "transactions")
            if self._recover_interrupted_locked():
                look_again()
            self.gamemaker_ide = detect_gamemaker_ide(self.project_root)
            if self.gamemaker_ide is not None:
                if self.gamemaker_ide["project_open"] and _env_bool(_IDE_BLOCK_ENV, default=False):
                    raise ValidationError(
                        self.gamemaker_ide["message"] + f" Refused because {_IDE_BLOCK_ENV} is on.",
                        details={"gamemaker_ide": self.gamemaker_ide},
                    )
                self.warnings.append(self.gamemaker_ide["message"])
            self._before_state = _snapshot_state(self.project_root)
            if not os.environ.get("GMS_MCP_LOCK_DIR", "").strip():
                self._before_view = current_project_view(self.project_root)
            if not self._strict_validation():
                self._baseline_errors = self._load_baseline_errors()
            recovery_root = self.project_root / ".gms_mcp" / "transactions"
            ensure_state_directory(recovery_root)
            self._tmp_dir = Path(tempfile.mkdtemp(prefix="tx-", dir=recovery_root))
            self._backup_root = self._tmp_dir / "project"
            self._backup_root.mkdir()
            self._journal_path = self._tmp_dir / "writes.jsonl"
            self._journal_path.write_text("", encoding="utf-8")
            self._persist_status("active")
            _fsync_directory(recovery_root)
        except Exception:
            self._cleanup_locked()
            raise

    def _activate_context(self) -> None:
        if self._journal_path is None or self._backup_root is None:
            raise RuntimeError("Cannot activate a transaction before its journal is ready")
        _ensure_transaction_audit_hook()
        context = _TransactionJournalContext(
            self.project_root, self._journal_path, self._backup_root, machine_lock_path=_lock_path()
        )
        self._journal_context = context
        self._context_token = _ACTIVE_TRANSACTION.set(context)

    def _deactivate_context(self) -> None:
        token = self._context_token
        if token is not None and _ACTIVE_TRANSACTION.get() is self._journal_context:
            _ACTIVE_TRANSACTION.reset(token)
        self._context_token = None
        self._journal_context = None

    def begin(self) -> None:
        self._begin_locked()
        self._activate_context()

    async def begin_async(self) -> None:
        begin_task = asyncio.create_task(asyncio.to_thread(self._begin_locked))
        try:
            await asyncio.shield(begin_task)
        except asyncio.CancelledError:
            try:
                await begin_task
            except Exception:
                pass
            await asyncio.to_thread(self._cleanup_locked)
            raise
        self._activate_context()

    def _add_rollback_conflict(self, relative: str, reason: str) -> None:
        self.rollback_conflicts.append({"path": relative, "reason": reason})

    def _sync_mutated_paths(self) -> None:
        """Persist project data before making a terminal journal status durable."""
        directories = set()
        for relative in _load_journal_paths(self._journal_path):
            target = _safe_relative_path(self.project_root, relative)
            if target is None:
                raise ValidationError(f"Unsafe transaction path before commit: {relative}")
            if target.is_file() and not target.is_symlink():
                _fsync_file(target)
            for parent in target.parents:
                if parent.is_dir():
                    directories.add(parent)
                if parent == self.project_root:
                    break
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            _fsync_directory(directory)

    def edit_versions(self) -> Iterator[tuple[str, Path | None, Path]]:
        """Yield the original and current paths of proven, journaled game edits."""
        assert self._backup_root is not None
        owned = _load_journal_owned_states(self._journal_path)
        for name in sorted(_load_journal_paths(self._journal_path)):
            if name.startswith(".gms_mcp/"):
                continue
            target = _safe_relative_path(self.project_root, name)
            if target is None:
                raise ValidationError("Invalid edit path.")
            backup = self._backup_root / name if name in self._before_state else None
            if backup is None and not target.exists():
                continue  # A temporary file that has already been published or removed.
            if backup is not None and not backup.exists():
                raise ValidationError(f"Original file unavailable for history: {name}")
            if backup is not None and _rollback_entry_matches(backup, target):
                continue  # An existing directory or unchanged file needs no history entry.
            yield name, backup, target
            current = _path_fingerprint(target)
            if current != owned.get(name) and not (name not in owned and current[0] == "directory" and backup is None):
                raise ValidationError(f"Cannot confirm edit ownership for history: {name}")

    def capture_mutation_state(self) -> None:
        """Checkpoint transaction-owned path state before validation or rollback."""
        if self._mutation_state_captured:
            return
        journal_paths = _load_journal_paths(self._journal_path)
        recorded_owned = _load_journal_owned_states(self._journal_path)
        original_states = {
            record["path"]: tuple(record["original"])
            for record in _load_journal_records(self._journal_path)
            if record["event"] != "owned"
        }
        owned_state: Dict[str, tuple[Any, ...]] = {}
        unproven: set[str] = set()
        for relative in journal_paths:
            target = _safe_relative_path(self.project_root, relative)
            if target is not None:
                current = _path_fingerprint(target)
                recorded = recorded_owned.get(relative)
                backup = _safe_backup_path(self._backup_root, relative) if self._backup_root is not None else None
                if backup is None or _path_fingerprint(backup) != original_states.get(relative):
                    owned_state[relative] = current
                    unproven.add(relative)
                    continue
                if backup is not None and _rollback_entry_matches(backup, target):
                    # A crash during recovery may have already restored this path.
                    owned_state[relative] = current
                    continue
                if recorded is not None:
                    owned_state[relative] = recorded
                else:
                    owned_state[relative] = current
                    original_exists = backup is not None and _path_exists(backup)
                    safely_structural = not original_exists and current[0] in {"directory", "absent"}
                    if not safely_structural:
                        unproven.add(relative)
        self._owned_mutation_state = owned_state
        self._unproven_owned_paths = unproven
        self._mutation_state_captured = True

    async def capture_mutation_state_async(self) -> None:
        await _run_thread_shielded(self.capture_mutation_state)

    def rollback(self) -> bool:
        # Rollback's own temporary files and restores are not transaction
        # mutations.  Suspend the audit context in this execution context.
        _ACTIVE_TRANSACTION.set(None)
        if self._rollback_attempted:
            return bool(self.rollback_complete)
        self._rollback_attempted = True
        if self._backup_root is None:
            self.rollback_complete = False
            return False

        self.rollback_conflicts = []
        journal_paths = _load_journal_paths(self._journal_path)
        look_again()
        self._touched = None
        current_state = _snapshot_state(self.project_root)
        for relative in sorted(_changed_project_paths(self._before_state, current_state) - journal_paths):
            self._add_rollback_conflict(relative, "change was not recorded in the transaction journal")
        for relative in sorted(self._unproven_owned_paths):
            self._add_rollback_conflict(relative, "transaction ownership was not recorded after mutation")
        if not journal_paths and self.rollback_conflicts:
            self.rollback_complete = False
            self.rolled_back = False
            self._after_state = current_state
            return False

        if journal_paths and not self._mutation_state_captured:
            for relative in sorted(journal_paths):
                self._add_rollback_conflict(relative, "transaction ownership checkpoint is missing")
            self.rollback_complete = False
            self.rolled_back = False
            self._after_state = current_state
            return False

        safe_paths: Dict[str, tuple[Path, Path]] = {}
        for relative in journal_paths:
            target = _safe_relative_path(self.project_root, relative)
            backup = _safe_backup_path(self._backup_root, relative)
            if target is None or backup is None:
                self._add_rollback_conflict(relative, "unsafe journal path")
                continue
            safe_paths[relative] = (target, backup)

        expected = self._owned_mutation_state
        owned_paths: Dict[str, tuple[Path, Path]] = {}
        for relative, paths in safe_paths.items():
            if relative in self._unproven_owned_paths:
                continue
            owned_fingerprint = expected.get(relative)
            if owned_fingerprint is None:
                self._add_rollback_conflict(relative, "path was journaled after the ownership checkpoint")
                continue
            if _path_fingerprint(paths[0]) != owned_fingerprint:
                self._add_rollback_conflict(relative, "path differs from the recorded transaction output")
                continue
            owned_paths[relative] = paths

        original_directories: List[tuple[str, Path, Path]] = []
        original_files: List[tuple[str, Path, Path]] = []
        created_paths: List[tuple[str, Path]] = []
        for relative, (target, backup) in owned_paths.items():
            if _path_exists(backup):
                if backup.is_dir() and not backup.is_symlink():
                    original_directories.append((relative, target, backup))
                else:
                    original_files.append((relative, target, backup))
            else:
                created_paths.append((relative, target))

        for relative, target, _backup in sorted(original_directories, key=lambda item: len(Path(item[0]).parts)):
            current = _path_fingerprint(target)
            if current != expected[relative]:
                self._add_rollback_conflict(relative, "path changed while rollback was being prepared")
                continue
            if current[0] == "absent":
                target.mkdir(parents=True, exist_ok=True)
            elif current[0] != "directory":
                self._add_rollback_conflict(relative, "cannot replace a non-directory with the original directory")
                continue
            try:
                shutil.copystat(_backup, target, follow_symlinks=False)
            except OSError as exc:
                self._add_rollback_conflict(relative, f"directory metadata restore failed: {exc}")

        for relative, target, backup in original_files:
            current = _path_fingerprint(target)
            if current != expected[relative]:
                self._add_rollback_conflict(relative, "path changed while rollback was being prepared")
                continue
            if current[0] == "directory":
                self._add_rollback_conflict(relative, "cannot replace a directory with the original file")
                continue
            try:
                if not _restore_file_atomically(backup, target, expected[relative]):
                    self._add_rollback_conflict(relative, "path changed before its original content could be restored")
            except OSError as exc:
                self._add_rollback_conflict(relative, f"restore failed: {exc}")

        created_directories: List[tuple[str, Path]] = []
        for relative, target in sorted(created_paths, key=lambda item: len(Path(item[0]).parts), reverse=True):
            current = _path_fingerprint(target)
            if current[0] == "absent":
                continue
            if current[0] == "directory":
                created_directories.append((relative, target))
                continue
            if current != expected[relative]:
                self._add_rollback_conflict(relative, "created path changed before it could be removed")
                continue
            try:
                target.unlink()
            except OSError as exc:
                self._add_rollback_conflict(relative, f"created path could not be removed: {exc}")

        for relative, target in sorted(
            created_directories,
            key=lambda item: len(Path(item[0]).parts),
            reverse=True,
        ):
            if not target.exists():
                continue
            try:
                target.rmdir()
            except OSError:
                self._add_rollback_conflict(
                    relative,
                    "created directory is not empty; preserving possible external content",
                )

        conflicted_paths = {conflict["path"] for conflict in self.rollback_conflicts}
        for relative, (target, backup) in owned_paths.items():
            if relative in conflicted_paths:
                continue
            try:
                restored = _rollback_entry_matches(backup, target)
            except OSError:
                restored = False
            if not restored:
                self._add_rollback_conflict(relative, "post-rollback verification did not match original content")

        self.rollback_complete = not self.rollback_conflicts
        look_again()
        self._after_state = _snapshot_state(self.project_root)
        if self.rollback_complete:
            try:
                self._sync_mutated_paths()
                self._persist_status("rolled_back")
            except (OSError, ValidationError) as exc:
                self._add_rollback_conflict("<recovery-state>", f"rollback durability checkpoint failed: {exc}")
                self.rollback_complete = False
        self.rolled_back = self.rollback_complete
        return self.rollback_complete

    async def rollback_async(self) -> bool:
        return await _run_thread_shielded(self.rollback)

    def commit(
        self,
        *,
        verify_compile: bool = False,
        before_commit: Callable[[Dict[str, Any]], Dict[str, Any] | None] | None = None,
    ) -> Dict[str, Any]:
        if not self._mutation_state_captured:
            self.capture_mutation_state()
        look_again()
        self.validation = self._validate_after_mutation()
        if not self.validation.success:
            rollback_complete = self.rollback()
            raise TransactionValidationError(
                (
                    "Project validation failed after mutation; changes were rolled back. "
                    "The listed errors were introduced by this operation: fix the inputs and retry."
                    if rollback_complete
                    else "Project validation failed and safe rollback could not restore every journaled path."
                ),
                details={"validation": self.validation.to_dict(), "transaction": self.to_dict()},
            )

        if verify_compile:
            try:
                self.compile_verification = compile_verify_project(self.project_root)
            finally:
                # Compile helpers can themselves write project files. Include
                # their exact owned states even when verification fails.
                self._mutation_state_captured = False
                self.capture_mutation_state()
                look_again()
            if self.compile_verification.get("toolchain_missing"):
                # Without a runtime or licence nothing here can compile, so the check is owed, not failed.
                self.warnings.append(
                    "Compile verification could not run: this machine has no GameMaker runtime or licence to "
                    "compile with. The change was kept unverified; run gm_verification_flush once GameMaker is set up."
                )
            elif not self.compile_verification.get("ok"):
                self._handle_failed_compile_verification()

        if verify_compile:
            self._after_state = _snapshot_state(self.project_root)
        else:
            self._look_for_changes()
        try:
            if before_commit is not None:
                try:
                    self.bookkeeping = before_commit(self.to_dict()) or {}
                finally:
                    # A partially written marker belongs to the same atomic
                    # mutation as the asset writes preceding it.
                    self._mutation_state_captured = False
                    self.capture_mutation_state()
                    # Only the marker can be new here; the rest was looked at a moment ago.
                    self._after_state = _refreshed_state(
                        self.project_root, self._after_state, self._owned_mutation_state
                    )
                    if self._touched is not None:
                        self._touched.update(self._owned_mutation_state)
            self._sync_mutated_paths()
            self._persist_status("committed")
        except BaseException:
            self.rollback()
            raise
        self.committed = True
        if self._baseline_errors is not None:
            self._store_baseline_errors(
                self._after_state,
                [*self.validation.preexisting_errors, *self.validation.errors],
            )
        verification = self.compile_verification or {}
        if verify_compile and (verification.get("ok") or verification.get("preexisting_errors")):
            # The next mutation's compile is then judged against this one's errors, without a compile of its own.
            _store_cached_errors(
                self.project_root, _COMPILE_BASELINE_FILE, self._after_state, verification.get("preexisting_errors", [])
            )
        return self.to_dict()

    def _handle_failed_compile_verification(self) -> None:
        """Keep a change whose compile errors the project already had; otherwise roll it back and raise."""
        verification = self.compile_verification or {}
        errors = list(verification.get("error_lines") or [])
        strict = self._strict_validation()
        baseline = (
            None if strict else _load_cached_errors(self.project_root, _COMPILE_BASELINE_FILE, self._before_state)
        )
        if errors and baseline is not None and set(errors) <= set(baseline):
            verification["preexisting_errors"] = errors
            self.warnings.append(
                "The project failed to compile before this change with these same errors, so the change was kept. "
                "Fix them before building: " + "; ".join(errors[:5]) + ("; ..." if len(errors) > 5 else "")
            )
            return
        # An error in a file this change wrote is the change's own: no baseline compile can excuse it.
        changed = _changed_project_paths(self._before_state, _snapshot_state(self.project_root))
        in_changed_files = bool(_compile_error_files(errors) & changed)
        rollback_complete = self.rollback()
        details = {
            "validation": self.validation.to_dict() if self.validation else None,
            "compile_verification": verification,
            "transaction": self.to_dict(),
        }
        if not rollback_complete:
            raise TransactionValidationError(
                "Compile verification failed and safe rollback could not restore every journaled path.",
                details=details,
            )
        failure = CompileVerificationFailed(
            "Compile verification failed after mutation; changes were rolled back.",
            errors=errors,
            baseline_unknown=bool(errors) and baseline is None and not in_changed_files and not strict,
            details=details,
        )
        if baseline is not None:
            raise explain_compile_failure(failure, baseline)
        raise failure

    async def commit_async(
        self,
        *,
        verify_compile: bool = False,
        before_commit: Callable[[Dict[str, Any]], Dict[str, Any] | None] | None = None,
    ) -> Dict[str, Any]:
        return await _run_thread_shielded(
            lambda: self.commit(verify_compile=verify_compile, before_commit=before_commit)
        )

    def _cleanup_locked(self) -> None:
        if self._tmp_dir and self._tmp_dir.exists() and (self.committed or self.rolled_back):
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        project_lock = self._project_lock
        self._project_lock = None
        if project_lock is not None:
            project_lock.release()

    def cleanup(self) -> None:
        self._deactivate_context()
        self._cleanup_locked()

    async def cleanup_async(self) -> None:
        self._deactivate_context()
        await _run_thread_shielded(self._cleanup_locked)

    def to_dict(self) -> Dict[str, Any]:
        after_state = self._after_state or _snapshot_state(self.project_root)
        return {
            **self.bookkeeping,
            "enabled": True,
            "tool": self.tool_name,
            "project_root": str(self.project_root),
            "committed": self.committed,
            "recovery_path": str(self._tmp_dir) if self._tmp_dir and not (self.committed or self.rolled_back) else None,
            "rolled_back": self.rolled_back,
            "rollback_complete": self.rollback_complete,
            "rollback_conflicts": self.rollback_conflicts,
            "ownership_checkpoint_captured": self._mutation_state_captured,
            "owned_path_count": len(self._owned_mutation_state),
            "changes": _summarize_changes(self._before_state, after_state, self._touched),
            "validation": self.validation.to_dict() if self.validation else None,
            "compile_verification": self.compile_verification,
            "gamemaker_ide": self.gamemaker_ide,
            "warnings": list(self.warnings),
        }
