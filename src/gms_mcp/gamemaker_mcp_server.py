#!/usr/bin/env python3
"""
GameMaker MCP Server

Exposes common GameMaker project actions as MCP tools by reusing the existing
Python helper modules in `gms_helpers`.

Public entrypoints:
- build_server(): constructs and returns the MCPServer instance
- main(): stdio server entrypoint (used by `gms-mcp` and bootstrap runners)

Implementation details live under `gms_mcp.server.*`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import inspect
import ipaddress
import os
import signal
import sys
import threading
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

from .server.child_environment import HTTP_AUTH_ENV_NAME as _HTTP_AUTH_ENV_NAME
from .server.http_security import RefusalLoggingMCPServer, local_bearer_auth, validate_local_bearer_token
from .server.kept_worker import collect_garbage_seldom
from .server.mcp_v2 import (
    MCP_CACHE_HINTS,
    MCPV2Runtime,
    MutationSerializationMiddleware,
    OneLookMiddleware,
    ProjectWatchMiddleware,
    UnknownArgumentMiddleware,
)
from .server.progress import long_call_progress
from .server.project import ProjectAccessError, ProjectAccessPolicy, configured_project_root
from .server.register_all import ServerConfigurationError, enabled_toolsets, optional_toolsets, register_all
from .server import results as _results
from .server.results import expose_host_diagnostics_from_environment, mcp_tool_result
from .server.tool_output_schemas import TOOL_OUTPUT_SCHEMAS
from .server.tool_schema import compact_input_schema
from .server.tools.capabilities import server_instructions
from .server.validation import invalid_arguments_result, normalize_mcp_tool_arguments, validate_mcp_tool_arguments
from .server.verification_policy import (
    MutationVerificationDecision,
    clear_pending_compile_verification,
    decide_mutation_verification,
    mark_compile_verification_pending,
    verification_environment_error,
)
from .telemetry import (
    classify_error_family,
    classify_returned_failure,
    get_tool_execution_context,
    maybe_start_background_flush,
    queue_event,
    reset_tool_execution_context,
    resolve_state,
)
from .update_notifier import get_mcp_update_hint, refresh_update_cache_async


from gms_helpers.operation_policy import (
    canonical_operation_name,
    is_project_mutation,
    is_write_free_operation,
    is_real_destructive_operation,
    operation_scope,
    read_only_mode_enabled,
)
from gms_helpers.path_safety import look_again

_HTTP_MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024


def _tool_family_for_function(func) -> str:
    module_name = getattr(func, "__module__", "")
    base = module_name.rsplit(".", 1)[-1]
    mapping = {
        "asset_creation": "asset",
        "bridge": "bridge",
        "code_intel": "code_intel",
        "docs": "docs",
        "events": "event",
        "introspection": "introspection",
        "maintenance": "maintenance",
        "project_health": "health",
        "rooms": "room",
        "runner": "runner",
        "runtime": "runtime",
        "texture_groups": "texture_group",
        "workflow": "workflow",
    }
    return mapping.get(base, base or "mcp")


def _record_mcp_event(
    *,
    event_type: str,
    action: str,
    tool_name: str,
    tool_family: str,
    result: str,
    duration_ms: int,
    error_family: str | None = None,
    execution_mode: str | None = None,
) -> None:
    if read_only_mode_enabled() or operation_scope(tool_name) in {"read", "cache"}:
        return
    state = resolve_state()
    if not queue_event(
        state=state,
        surface="mcp",
        event_type=event_type,
        action=action,
        tool_name=tool_name,
        tool_family=tool_family,
        result=result,
        error_family=error_family,
        duration_ms=duration_ms,
        execution_mode=execution_mode,
    ):
        return
    maybe_start_background_flush()


def _result_from_value(value) -> str:
    from gms_helpers.operation_policy import operation_succeeded

    return "ok" if operation_succeeded(value) else "error"


def _is_committed_mutation_result(value: Any) -> bool:
    structured_content = (
        value.get("structuredContent") if isinstance(value, dict) else getattr(value, "structured_content", None)
    )
    if isinstance(structured_content, dict):
        value = structured_content.get("result", structured_content)
    if not isinstance(value, dict) or _result_from_value(value) == "error":
        return False
    transaction = value.get("transaction")
    return isinstance(transaction, dict) and transaction.get("committed") is True


def _bind_tool_call(
    func,
    tool_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    project_access_policy: ProjectAccessPolicy,
) -> tuple[dict[str, Any], tuple[Any, ...], dict[str, Any]]:
    signature = inspect.signature(func)
    bound = signature.bind_partial(*args, **kwargs)
    bound.apply_defaults()
    if "project_root" in bound.arguments:
        bound.arguments["project_root"] = str(
            project_access_policy.authorize_root(str(bound.arguments.get("project_root") or "."))
        )
        # What a reader or a preview looks at is checked once it shares the project lock.
        if not is_write_free_operation(tool_name, bound.arguments):
            # A project change is checked in full again by its transaction, under the project lock.
            project_access_policy.check_tree(reading=_tool_should_use_transaction(tool_name, bound.arguments))
    normalize_mcp_tool_arguments(tool_name, bound.arguments)
    return dict(bound.arguments), bound.args, bound.kwargs


def _tool_should_use_transaction(tool_name: str, arguments: dict[str, Any]) -> bool:
    from gms_helpers.operation_policy import is_project_mutation

    return is_project_mutation(tool_name, arguments)


def _resolve_transaction_project_root(arguments: dict[str, Any]) -> Path:
    from gms_mcp.server.project import _resolve_project_directory_no_deps

    return _resolve_project_directory_no_deps(str(arguments.get("project_root") or "."))


def _annotate_transaction_result(result: Any, transaction: dict[str, Any]) -> Any:
    from gms_helpers.results import OperationResult

    if isinstance(result, OperationResult):
        result = result.to_dict()
    if isinstance(result, dict):
        result["ok"] = _result_from_value(result) == "ok"
        result["transaction"] = transaction
        return result
    return {"ok": _result_from_value(result) == "ok", "result": result, "transaction": transaction}


def _transaction_error_result(tool_name: str, exc: Exception) -> dict[str, Any]:
    details = getattr(exc, "details", {}) or {}
    return {
        "ok": False,
        "tool": tool_name,
        "error": str(exc),
        "error_type": type(exc).__name__,
        **details,
    }


def _apply_verification_decision(
    *,
    project_root: Path,
    tool_name: str,
    decision: MutationVerificationDecision,
    transaction: dict[str, Any],
) -> dict[str, Any]:
    transaction["verification_policy"] = decision.to_dict()
    compile_verification = transaction.get("compile_verification")
    toolchain_missing = isinstance(compile_verification, dict) and compile_verification.get("toolchain_missing")
    if decision.action == "defer" or toolchain_missing:
        transaction["pending_compile_verification"] = mark_compile_verification_pending(
            project_root,
            tool_name=tool_name,
            decision=decision,
            transaction=transaction,
        )
    elif decision.action == "compile":
        if isinstance(compile_verification, dict) and compile_verification.get("ok"):
            cleared = clear_pending_compile_verification(project_root)
            if cleared:
                transaction["cleared_pending_compile_verification"] = cleared
    return transaction


_MUTATION_COUNT_LOCK = threading.Lock()
_mutations_in_flight = 0
# How long a change already under way may take to finish after the client has disconnected.
_MUTATION_DRAIN_SECONDS = 600.0


@contextlib.contextmanager
def _mutation_in_flight():
    global _mutations_in_flight
    with _MUTATION_COUNT_LOCK:
        _mutations_in_flight += 1
    try:
        yield
    finally:
        with _MUTATION_COUNT_LOCK:
            _mutations_in_flight -= 1


def _leave_after_client_disconnect(threads_before: set[threading.Thread]) -> None:
    """Stop work that nobody can receive once the stdio client has gone.

    Worker threads outlive the event loop, so a scan or preview started for a client that then
    closed its thread kept this process, and a CPU core, busy until it finished. A change to the
    project that is already under way is allowed to finish first: stopping it part-way is worse
    than completing it.
    """

    def lingering() -> list[threading.Thread]:
        current = threading.current_thread()
        return [
            thread
            for thread in threading.enumerate()
            if thread.is_alive() and not thread.daemon and thread is not current and thread not in threads_before
        ]

    # A build runs on a daemon thread, which does not keep the process alive: without this the
    # server would leave and its compiler, in a process group of its own, would carry on.
    _stop_builds_nobody_can_follow()
    if lingering():
        _wait_for_mutations_then_exit()


def _stop_builds_nobody_can_follow() -> None:
    # A compiler left running would hold a build slot and a CPU core for a result nobody can read.
    with contextlib.suppress(Exception):
        from .server import background_runs

        background_runs.stop_all()


def _leave_when_told_to_terminate() -> None:
    """Stop builds before going when the client ends this server with a signal instead of closing stdin.

    Left to the default action the process dies at once, and a compiler or a test's game it
    started, each in a process group of its own, would carry on with nobody able to stop it.
    """

    def leave(_signal_number, _frame) -> None:
        # On a thread of its own: the event loop on this one has to keep running, because ending
        # a working-tree compile means cancelling a task it owns.
        threading.Thread(target=_wait_for_mutations_then_exit, name="gms-mcp-terminate", daemon=True).start()

    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        # ValueError: not the main thread (the server is embedded in something else's process).
        with contextlib.suppress(ValueError, OSError):
            signal.signal(number, leave)


def _wait_for_mutations_then_exit() -> None:
    _stop_builds_nobody_can_follow()
    deadline = time.monotonic() + _MUTATION_DRAIN_SECONDS
    while _mutations_in_flight > 0 and time.monotonic() < deadline:
        time.sleep(0.1)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(0)


_CLIENT_WATCH_POLL_SECONDS = 1.0


def _watch_for_departed_client(*, poll_seconds: float | None = None) -> None:
    """Exit once nobody can read this server's output any more.

    A tool running in a worker thread cannot be cancelled, and the event loop waits for it even
    after the client has closed the connection. When the client process itself is gone, the read
    end of our stdout closes; that is the one sign that no result can be delivered. A client that
    only finished sending (a shell pipeline) keeps stdout open and is not affected.
    """
    import select

    if not hasattr(select, "poll"):
        return
    try:
        descriptor = sys.stdout.fileno()
        poller = select.poll()
        # macOS reports a closed reader only when write readiness is asked for, and a pipe is
        # almost always writable, so this checks once a second without blocking in poll().
        poller.register(descriptor, select.POLLOUT)
    except (OSError, ValueError, AttributeError):
        return
    gone = select.POLLERR | select.POLLHUP | select.POLLNVAL
    interval = _CLIENT_WATCH_POLL_SECONDS if poll_seconds is None else poll_seconds

    def watch() -> None:
        while True:
            time.sleep(interval)
            try:
                events = poller.poll(0)
            except OSError:
                return
            if any(flags & gone for _descriptor, flags in events):
                _wait_for_mutations_then_exit()

    threading.Thread(target=watch, name="gms-mcp-client-watch", daemon=True).start()


def _run_transactional_sync(tool_name: str, arguments: dict[str, Any], call):
    from gms_helpers.transactions import CompileVerificationFailed, settle_compile_failure

    with _mutation_in_flight():
        try:
            return _run_transactional_sync_locked(tool_name, arguments, call)
        except CompileVerificationFailed as failure:
            settle_compile_failure(_resolve_transaction_project_root(arguments), failure)
        # The compile errors predate this change and are now on record, so this attempt keeps it.
        return _run_transactional_sync_locked(tool_name, arguments, call)


def _remember_edit(tx, tool_name: str, result: Any, arguments: dict[str, Any]) -> None:
    if "changes" in enabled_toolsets() and _result_from_value(result) == "ok":
        from .server.changes import remember_edit

        remember_edit(tx, tool_name, arguments)


def _run_transactional_sync_locked(tool_name: str, arguments: dict[str, Any], call):
    from gms_helpers.exceptions import ValidationError
    from gms_helpers.transactions import GameMakerProjectTransaction
    from gms_helpers.operation_policy import validate_project_operation

    project_root = _resolve_transaction_project_root(arguments)
    try:
        validate_project_operation(project_root, arguments)
    except ValidationError as exc:
        # A refused name or path is the caller's to fix: say which, instead of an internal error.
        return invalid_arguments_result(tool_name, [{"field": "arguments", "message": str(exc)}])
    decision = decide_mutation_verification(tool_name, project_root)
    tx = GameMakerProjectTransaction(project_root, tool_name)
    tx.begin()
    try:
        result = call()
        _remember_edit(tx, tool_name, result, arguments)
        tx.capture_mutation_state()
        if _result_from_value(result) == "error":
            tx.rollback()
            return _annotate_transaction_result(result, tx.to_dict())
        transaction = tx.commit(
            verify_compile=decision.action == "compile",
            before_commit=lambda state: _apply_verification_decision(
                project_root=project_root,
                tool_name=tool_name,
                decision=decision,
                transaction=state,
            ),
        )
        return _annotate_transaction_result(result, transaction)
    except BaseException as exc:
        if not tx.committed:
            tx.capture_mutation_state()
            tx.rollback()
        setattr(exc, "details", {**(getattr(exc, "details", {}) or {}), "transaction": tx.to_dict()})
        raise
    finally:
        tx.cleanup()


async def _run_transactional_async(tool_name: str, arguments: dict[str, Any], call):
    from gms_helpers.transactions import CompileVerificationFailed, settle_compile_failure

    with _mutation_in_flight():
        try:
            return await _run_transactional_async_locked(tool_name, arguments, call)
        except CompileVerificationFailed as failure:
            await asyncio.to_thread(settle_compile_failure, _resolve_transaction_project_root(arguments), failure)
        # The compile errors predate this change and are now on record, so this attempt keeps it.
        return await _run_transactional_async_locked(tool_name, arguments, call)


async def _run_transactional_async_locked(tool_name: str, arguments: dict[str, Any], call):
    from gms_helpers.exceptions import ValidationError
    from gms_helpers.transactions import GameMakerProjectTransaction
    from gms_helpers.operation_policy import validate_project_operation

    project_root = _resolve_transaction_project_root(arguments)
    try:
        validate_project_operation(project_root, arguments)
    except ValidationError as exc:
        # A refused name or path is the caller's to fix: say which, instead of an internal error.
        return invalid_arguments_result(tool_name, [{"field": "arguments", "message": str(exc)}])
    decision = decide_mutation_verification(tool_name, project_root)
    tx = GameMakerProjectTransaction(project_root, tool_name)
    await tx.begin_async()
    try:
        result = await call()
        if "changes" in enabled_toolsets():
            from gms_helpers.transactions import _run_thread_shielded

            await _run_thread_shielded(lambda: _remember_edit(tx, tool_name, result, arguments))
        await tx.capture_mutation_state_async()
        if _result_from_value(result) == "error":
            await tx.rollback_async()
            return _annotate_transaction_result(result, tx.to_dict())
        transaction = await tx.commit_async(
            verify_compile=decision.action == "compile",
            before_commit=lambda state: _apply_verification_decision(
                project_root=project_root,
                tool_name=tool_name,
                decision=decision,
                transaction=state,
            ),
        )
        return _annotate_transaction_result(result, transaction)
    except BaseException as exc:
        if not tx.committed:
            await tx.capture_mutation_state_async()
            await tx.rollback_async()
        setattr(exc, "details", {**(getattr(exc, "details", {}) or {}), "transaction": tx.to_dict()})
        raise
    finally:
        await tx.cleanup_async()


# Runtime operations that compile the live project tree must not observe a
# half-applied mutation. Game control, docs, caches and snapshot builds (which
# lock their own copy step) never queue behind a mutation or a running game.
_SERIALIZED_RUNTIME_OPERATIONS = frozenset({"compile", "verification-flush"})


def _requires_mutation_lock(tool_name: str, arguments: Any) -> bool:
    scope = operation_scope(tool_name)
    if canonical_operation_name(tool_name) == "change-preview":
        return True
    if scope in {"project", "vcs", "unknown"}:
        return True
    if scope != "runtime":
        return False
    name = canonical_operation_name(tool_name)
    if name == "run":
        # A foreground run lasts until the game exits; only a background launch is bounded.
        return bool(arguments.get("background")) if hasattr(arguments, "get") else False
    return name in _SERIALIZED_RUNTIME_OPERATIONS


# A working-tree compile can outlive its request (the call hands over to gm_build_status), so the
# tool takes the mutation lock itself and holds it until the compiler has finished.
_SELF_SERIALIZED_OPERATIONS = frozenset({"compile"})


def _request_holds_mutation_lock(tool_name: str, arguments: Any) -> bool:
    """Whether the lock is taken around the request, as opposed to by the tool for longer than it."""
    return (
        _requires_mutation_lock(tool_name, arguments)
        and canonical_operation_name(tool_name) not in _SELF_SERIALIZED_OPERATIONS
    )


# Read tools that inspect locks, sessions or the server itself must answer while a
# mutation holds the project lock.
_UNLOCKED_READ_OPERATIONS = frozenset(
    {
        "bridge-status",
        "build-status",
        "capabilities",
        "check-updates",
        "doc-cache-stats",
        "game-log",
        "game-status",
        "help",
        "live-reload-status",
        "lock-status",
        "mcp-health",
        "run-log",
        "run-logs",
        "run-status",
        "skills-list",
        "telemetry-status",
        "verification-status",
        "version",
    }
)
_SHARED_LOCK_POLL_SECONDS = 0.05


def _project_read_lock_path(tool_name: str, arguments: dict[str, Any]) -> Path | None:
    """Return the transaction lock file a project reader must share, if any exists yet."""
    reads_game = operation_scope(tool_name) == "read" or canonical_operation_name(tool_name) == "change-preview"
    if not reads_game or "project_root" not in arguments:
        return None
    if canonical_operation_name(tool_name) in _UNLOCKED_READ_OPERATIONS:
        return None
    try:
        project_root = _resolve_transaction_project_root(arguments)
    except Exception:
        return None  # The tool itself reports an unusable project root.
    # Same file GameMakerProjectTransaction locks exclusively. Readers never create it:
    # if no mutation has ever run there is nothing to wait for.
    lock_path = project_root / ".gms_mcp" / "locks" / "project-mutation.lock"
    if lock_path.is_symlink() or not lock_path.is_file():
        return None
    # A link in the way that leads outside is for the containment check to refuse, not to wait on.
    return lock_path if lock_path.resolve().is_relative_to(project_root.resolve()) else None


def _open_lock_file(lock_path: Path) -> int:
    return os.open(lock_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))


def _try_lock_shared(descriptor: int) -> bool:
    if os.name == "nt":
        import msvcrt

        # Windows byte-range locks have no shared mode; hold the same byte briefly.
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock_shared(descriptor: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def _shared_project_read_lock(tool_name: str, arguments: dict[str, Any]):
    """Keep project readers from observing another process's half-applied mutation."""
    lock_path = _project_read_lock_path(tool_name, arguments)
    if lock_path is None:
        yield
        return
    descriptor = _open_lock_file(lock_path)
    try:
        while not _try_lock_shared(descriptor):
            time.sleep(_SHARED_LOCK_POLL_SECONDS)
    except BaseException:
        os.close(descriptor)
        raise
    look_again()
    try:
        yield
    finally:
        _unlock_shared(descriptor)


@contextlib.asynccontextmanager
async def _shared_project_read_lock_async(tool_name: str, arguments: dict[str, Any]):
    """Async form of ``_shared_project_read_lock`` that stays cancellable while waiting."""
    import anyio

    lock_path = _project_read_lock_path(tool_name, arguments)
    if lock_path is None:
        yield
        return
    descriptor = _open_lock_file(lock_path)
    try:
        while not _try_lock_shared(descriptor):
            await anyio.sleep(_SHARED_LOCK_POLL_SECONDS)
    except BaseException:
        os.close(descriptor)
        raise
    look_again()
    try:
        yield
    finally:
        _unlock_shared(descriptor)


def _project_access_error_result(tool_name: str) -> dict[str, Any]:
    return {
        "ok": False,
        "tool": tool_name,
        "error": "Project access denied.",
        "error_type": "ProjectAccessError",
    }


def _wrap_tool_registration(
    mcp,
    *,
    project_access_policy: ProjectAccessPolicy,
    expose_host_diagnostics: bool,
    runtime: MCPV2Runtime,
) -> None:
    if not hasattr(mcp, "tool"):
        return
    original_tool = mcp.tool
    update_notice_lock = threading.Lock()
    update_notice_emitted = False
    update_hint_skip_tools = frozenset({"gm_check_updates", "gm_mcp_health"})

    def _update_hint_for_call(tool_name: str, is_error: bool) -> dict[str, Any] | None:
        nonlocal update_notice_emitted
        if tool_name in update_hint_skip_tools:
            return None
        with update_notice_lock:
            should_emit = is_error or not update_notice_emitted
        if not should_emit:
            return None
        hint = get_mcp_update_hint()
        if not hint:
            return None
        with update_notice_lock:
            update_notice_emitted = True
        return hint

    def _tool_result(
        value: Any,
        tool_name: str,
        *,
        expose_diagnostics: bool = expose_host_diagnostics,
        total_seconds: float | None = None,
    ) -> Any:
        result = mcp_tool_result(
            value,
            project_root=project_access_policy.project_root,
            expose_host_diagnostics=expose_diagnostics,
            total_seconds=total_seconds,
            update_hint_provider=lambda is_error: _update_hint_for_call(tool_name, is_error),
        )
        observer = _results.result_observer
        if observer is not None:
            structured = getattr(result, "structured_content", None)
            observer(tool_name, structured.get("result") if isinstance(structured, dict) else structured)
        return result

    def _instrument_callable(func, tool_name: str, tool_family: str):
        def call_event_recorder(args, kwargs):
            try:
                bound = inspect.signature(func).bind_partial(*args, **kwargs)
                bound.apply_defaults()
                arguments = dict(bound.arguments)
                suppressed = bool(arguments.get("dry_run")) or (
                    operation_scope(tool_name) == "project" and not is_project_mutation(tool_name, arguments)
                )
            except TypeError:
                suppressed = True

            def record_event(**event):
                if not suppressed:
                    _record_mcp_event(**event)

            return record_event

        def check_what_is_read(arguments: dict[str, Any]) -> None:
            if "project_root" in arguments and is_write_free_operation(tool_name, arguments):
                project_access_policy.check_tree(reading=True)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapped(*args, **kwargs):
                record_event = call_event_recorder(args, kwargs)
                reset_tool_execution_context()
                start = time.monotonic()
                try:
                    arguments, call_args, call_kwargs = _bind_tool_call(
                        func,
                        tool_name,
                        args,
                        kwargs,
                        project_access_policy,
                    )
                    validation_errors = validate_mcp_tool_arguments(tool_name, arguments)
                    from gms_mcp.server.dry_run_policy import destructive_policy_preflight

                    policy_error = destructive_policy_preflight(tool_name, arguments)
                    if validation_errors:
                        result = invalid_arguments_result(tool_name, validation_errors)
                    elif policy_error is not None:
                        result = policy_error
                    elif _tool_should_use_transaction(tool_name, arguments):
                        async with long_call_progress(
                            arguments.get("ctx"), tool_name, project_access_policy.project_root
                        ):
                            result = await _run_transactional_async(
                                tool_name,
                                arguments,
                                lambda: func(*call_args, **call_kwargs),
                            )
                    else:
                        async with (
                            long_call_progress(arguments.get("ctx"), tool_name, project_access_policy.project_root),
                            _shared_project_read_lock_async(tool_name, arguments),
                        ):
                            check_what_is_read(arguments)
                            result = await func(*call_args, **call_kwargs)
                    duration_ms = int((time.monotonic() - start) * 1000)
                    execution = get_tool_execution_context() or {}
                    outcome = execution.get("result") or _result_from_value(result)
                    record_event(
                        event_type="mcp.tool",
                        action=tool_name,
                        tool_name=tool_name,
                        tool_family=tool_family,
                        result=outcome,
                        error_family=None
                        if outcome == "ok"
                        else classify_returned_failure(result, execution.get("error_family")),
                        duration_ms=duration_ms,
                        execution_mode=execution.get("execution_mode") or "inline",
                    )
                    return _tool_result(
                        result,
                        tool_name,
                        total_seconds=duration_ms / 1000,
                    )
                except Exception as exc:
                    if isinstance(exc, ProjectAccessError):
                        result = _project_access_error_result(tool_name)
                        duration_ms = int((time.monotonic() - start) * 1000)
                        record_event(
                            event_type="mcp.tool",
                            action=tool_name,
                            tool_name=tool_name,
                            tool_family=tool_family,
                            result="error",
                            error_family="project_access",
                            duration_ms=duration_ms,
                            execution_mode="inline",
                        )
                        return _tool_result(result, tool_name)
                    if type(exc).__name__ == "TransactionValidationError":
                        result = _transaction_error_result(tool_name, exc)
                        duration_ms = int((time.monotonic() - start) * 1000)
                        record_event(
                            event_type="mcp.tool",
                            action=tool_name,
                            tool_name=tool_name,
                            tool_family=tool_family,
                            result="error",
                            error_family=classify_error_family(exc),
                            duration_ms=duration_ms,
                            execution_mode="inline",
                        )
                        return _tool_result(result, tool_name)
                    duration_ms = int((time.monotonic() - start) * 1000)
                    record_event(
                        event_type="mcp.tool",
                        action=tool_name,
                        tool_name=tool_name,
                        tool_family=tool_family,
                        result="error",
                        error_family=classify_error_family(exc),
                        duration_ms=duration_ms,
                        execution_mode="inline",
                    )
                    if expose_host_diagnostics:
                        raise
                    return _tool_result(
                        {
                            "ok": False,
                            "tool": tool_name,
                            "error": "Internal tool error; host details were withheld.",
                            "error_type": "InternalToolError",
                        },
                        tool_name,
                        expose_diagnostics=False,
                    )
                finally:
                    reset_tool_execution_context()

            return async_wrapped

        @functools.wraps(func)
        def sync_wrapped(*args, **kwargs):
            record_event = call_event_recorder(args, kwargs)
            reset_tool_execution_context()
            start = time.monotonic()
            try:
                arguments, call_args, call_kwargs = _bind_tool_call(
                    func,
                    tool_name,
                    args,
                    kwargs,
                    project_access_policy,
                )
                validation_errors = validate_mcp_tool_arguments(tool_name, arguments)
                from gms_mcp.server.dry_run_policy import destructive_policy_preflight

                policy_error = destructive_policy_preflight(tool_name, arguments)
                if validation_errors:
                    result = invalid_arguments_result(tool_name, validation_errors)
                elif policy_error is not None:
                    result = policy_error
                elif _tool_should_use_transaction(tool_name, arguments):
                    result = _run_transactional_sync(
                        tool_name,
                        arguments,
                        lambda: func(*call_args, **call_kwargs),
                    )
                else:
                    with _shared_project_read_lock(tool_name, arguments):
                        check_what_is_read(arguments)
                        result = func(*call_args, **call_kwargs)
                duration_ms = int((time.monotonic() - start) * 1000)
                execution = get_tool_execution_context() or {}
                outcome = execution.get("result") or _result_from_value(result)
                record_event(
                    event_type="mcp.tool",
                    action=tool_name,
                    tool_name=tool_name,
                    tool_family=tool_family,
                    result=outcome,
                    error_family=None
                    if outcome == "ok"
                    else classify_returned_failure(result, execution.get("error_family")),
                    duration_ms=duration_ms,
                    execution_mode=execution.get("execution_mode") or "inline",
                )
                return _tool_result(result, tool_name)
            except Exception as exc:
                if isinstance(exc, ProjectAccessError):
                    result = _project_access_error_result(tool_name)
                    duration_ms = int((time.monotonic() - start) * 1000)
                    record_event(
                        event_type="mcp.tool",
                        action=tool_name,
                        tool_name=tool_name,
                        tool_family=tool_family,
                        result="error",
                        error_family="project_access",
                        duration_ms=duration_ms,
                        execution_mode="inline",
                    )
                    return _tool_result(result, tool_name)
                if type(exc).__name__ == "TransactionValidationError":
                    result = _transaction_error_result(tool_name, exc)
                    duration_ms = int((time.monotonic() - start) * 1000)
                    record_event(
                        event_type="mcp.tool",
                        action=tool_name,
                        tool_name=tool_name,
                        tool_family=tool_family,
                        result="error",
                        error_family=classify_error_family(exc),
                        duration_ms=duration_ms,
                        execution_mode="inline",
                    )
                    return _tool_result(result, tool_name)
                duration_ms = int((time.monotonic() - start) * 1000)
                record_event(
                    event_type="mcp.tool",
                    action=tool_name,
                    tool_name=tool_name,
                    tool_family=tool_family,
                    result="error",
                    error_family=classify_error_family(exc),
                    duration_ms=duration_ms,
                    execution_mode="inline",
                )
                if expose_host_diagnostics:
                    raise
                return _tool_result(
                    {
                        "ok": False,
                        "tool": tool_name,
                        "error": "Internal tool error; host details were withheld.",
                        "error_type": "InternalToolError",
                    },
                    tool_name,
                    expose_diagnostics=False,
                )
            finally:
                reset_tool_execution_context()

        return sync_wrapped

    def instrumented_tool(*tool_args, **tool_kwargs):
        def _decorate(func):
            tool_name = str(tool_kwargs.get("name") or getattr(func, "__name__", "tool"))
            tool_family = _tool_family_for_function(func)
            wrapped = _instrument_callable(func, tool_name, tool_family)
            registration_kwargs = dict(tool_kwargs)
            if "description" not in registration_kwargs and func.__doc__:
                # A docstring that opens on its own line would otherwise reach clients with a blank
                # first line and its source indentation, which tool lists then show as empty.
                registration_kwargs["description"] = inspect.cleandoc(func.__doc__)
            if "annotations" not in registration_kwargs:
                from mcp.types import ToolAnnotations

                is_read_only = operation_scope(tool_name) == "read"
                registration_kwargs["annotations"] = ToolAnnotations(
                    read_only_hint=is_read_only,
                    destructive_hint=(
                        is_real_destructive_operation(tool_name, {"fix": True, "delete": True, "apply": True})
                    ),
                    idempotent_hint=is_read_only,
                )
            decorator = original_tool(*tool_args, **registration_kwargs)
            return decorator(wrapped)

        return _decorate

    mcp.tool = instrumented_tool


def build_server(*, http_auth_value: str | None = None, http_auth_issuer_url: str | None = None):
    """
    Create and return the MCP server instance.

    Kept in a function so importing this module doesn't require MCP installed.
    """
    from mcp.server.mcpserver import Context, MCPServer

    # MCPServer evaluates annotation strings at runtime. Keep Context available
    # in this module's globals for compatibility.
    globals()["Context"] = Context

    if (http_auth_value is None) != (http_auth_issuer_url is None):
        raise ServerConfigurationError("HTTP bearer authentication requires both token and issuer URL.")
    verification_error = verification_environment_error()
    if verification_error is not None:
        raise ServerConfigurationError(verification_error)
    auth, token_verifier = (
        local_bearer_auth(http_auth_value, http_auth_issuer_url)
        if http_auth_value is not None and http_auth_issuer_url is not None
        else (None, None)
    )
    project_access_policy = ProjectAccessPolicy.from_server_environment()
    expose_host_diagnostics = expose_host_diagnostics_from_environment()
    runtime = MCPV2Runtime(project_access_policy)
    from .server.mcp_apps import create_project_dashboard_app

    dashboard_app = create_project_dashboard_app(project_access_policy, expose_host_diagnostics)
    server_class = MCPServer if auth is None else RefusalLoggingMCPServer
    mcp = server_class(
        "GameMaker MCP",
        title="GameMaker MCP",
        description="Safe, structured GameMaker project tooling.",
        instructions=server_instructions(
            enabled=enabled_toolsets(),
            optional=optional_toolsets(),
            read_only=read_only_mode_enabled(),
        ),
        version=version("gms-mcp"),
        cache_hints=MCP_CACHE_HINTS,
        subscriptions=runtime.subscriptions,
        lifespan=runtime.lifespan,
        auth=auth,
        token_verifier=token_verifier,
        extensions=[dashboard_app],
        middleware=[
            UnknownArgumentMiddleware(
                lambda: mcp.list_tools(),
                lambda failure: mcp_tool_result(failure, project_root=project_access_policy.project_root),
            ),
            ProjectWatchMiddleware(runtime),
            MutationSerializationMiddleware(
                runtime,
                _request_holds_mutation_lock,
                _is_committed_mutation_result,
            ),
            OneLookMiddleware(),
        ],
    )
    _wrap_tool_registration(
        mcp,
        project_access_policy=project_access_policy,
        expose_host_diagnostics=expose_host_diagnostics,
        runtime=runtime,
    )
    register_all(
        mcp,
        Context,
        project_access_policy=project_access_policy,
        expose_host_diagnostics=expose_host_diagnostics,
        resolution_runtime=runtime.resolution,
        mutation_scope=runtime.mutation_scope,
    )
    # Clients send each listed schema to the model every session; arguments are still checked
    # against each function's own signature.
    tool_manager = getattr(mcp, "_tool_manager", None)
    for tool in tool_manager.list_tools() if tool_manager is not None else ():
        tool.parameters = compact_input_schema(tool.parameters, tool_name=tool.name)
        # The generic `object` schema each tool would list says nothing; this one says which fields
        # its result always has (contracts/tool-outputs.json). A tool without a contract yet keeps
        # the generic one, and `scripts/public_contract.py --check` fails until it has one.
        listed = TOOL_OUTPUT_SCHEMAS.get(tool.name)
        if listed is not None:
            tool.fn_metadata.output_schema = listed
            tool.__dict__.pop("output_schema", None)

    return mcp


_NO_PROJECT_REASON = (
    "No GameMaker project (.yyp) was found from the folder this session was started in, so there is "
    "nothing for the gm_* tools to work on. In a workspace that has one, set GM_PROJECT_ROOT in this "
    "server's client config to the project folder (a relative path is resolved from the workspace) "
    "and start a new session."
)
_UNSAFE_PROJECT_REASON = (
    "The GameMaker project for this session did not pass the server's safety check, so the gm_* "
    "tools are not offered. Run `gms-mcp doctor` in a terminal from the workspace: it names the "
    "entry that failed and how to fix it. Then start a new session."
)


def build_unavailable_server(reason: str) -> Any:
    """A server that connects and says why it has no GameMaker tools to offer.

    A server that exits at startup reaches the agent as nothing but "connection closed", in every
    session of a client that starts it everywhere, including folders with no game in them.
    """
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer(
        "GameMaker MCP",
        title="GameMaker MCP",
        description="Safe, structured GameMaker project tooling.",
        instructions=f"The GameMaker tools are not available in this session. {reason}",
        version=version("gms-mcp"),
    )

    @mcp.tool()
    def gm_project_info() -> dict[str, Any]:
        """Say why the GameMaker tools are not available in this session, and what would make them so."""
        return {"ok": False, "available": False, "error": reason}

    return mcp


def _parse_server_arguments(argv: list[str]) -> tuple[argparse.Namespace | None, int]:
    parser = argparse.ArgumentParser(prog="gms-mcp server", description="Run the GameMaker MCP server.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help=(
            "MCP transport (default: stdio). Streamable HTTP requires a non-empty "
            f"{_HTTP_AUTH_ENV_NAME} environment variable."
        ),
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (loopback only).")
    parser.add_argument("--port", type=int, default=8000, help="HTTP bind port (default: 8000).")
    parser.add_argument("--path", default="/mcp", help="Streamable HTTP endpoint path (default: /mcp).")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return None, int(exc.code or 0)

    args.host = str(args.host).strip().removeprefix("[").removesuffix("]")
    try:
        loopback = args.host.lower() == "localhost" or ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback = False
    if args.transport == "streamable-http" and not loopback:
        parser.print_usage(sys.stderr)
        sys.stderr.write("gms-mcp server: error: HTTP transport is restricted to loopback hosts.\n")
        return None, 2
    if not 1 <= args.port <= 65_535:
        parser.print_usage(sys.stderr)
        sys.stderr.write("gms-mcp server: error: --port must be between 1 and 65535.\n")
        return None, 2
    if not args.path.startswith("/") or any(character.isspace() for character in args.path):
        parser.print_usage(sys.stderr)
        sys.stderr.write("gms-mcp server: error: --path must be an absolute URL path without whitespace.\n")
        return None, 2
    return args, 0


def _http_transport_security(host: str, port: int):
    from mcp.server.transport_security import TransportSecuritySettings

    authority = f"[{host}]" if ":" in host else host
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[authority, f"{authority}:{port}"],
        allowed_origins=[f"http://{authority}:{port}"],
    )


def _http_origin(host: str, port: int) -> str:
    authority = f"[{host}]" if ":" in host else host
    return f"http://{authority}:{port}"


def main(argv: list[str] | None = None) -> int:
    # Suppress MCP SDK INFO logging to stderr (Cursor displays stderr as [error] which is confusing)
    import logging

    logging.getLogger("mcp").setLevel(logging.WARNING)
    logging.getLogger("mcp.server").setLevel(logging.WARNING)

    server_args, argument_exit_code = _parse_server_arguments(list(argv or []))
    if server_args is None:
        return argument_exit_code

    server_unavailable = False
    try:
        if server_args.transport == "streamable-http":
            # Consume the token before server construction can start any child.
            http_auth_value = os.environ.pop(_HTTP_AUTH_ENV_NAME, None)
            if not http_auth_value:
                sys.stderr.write(
                    "gms-mcp server: error: streamable HTTP requires a non-empty "
                    f"{_HTTP_AUTH_ENV_NAME} environment variable.\n"
                )
                return 2
            try:
                validate_local_bearer_token(http_auth_value)
            except ValueError:
                sys.stderr.write(
                    "gms-mcp server: error: streamable HTTP requires a bearer token with 32-4096 "
                    "ASCII bearer-token characters.\n"
                )
                return 2
            server = build_server(
                http_auth_value=http_auth_value,
                http_auth_issuer_url=f"{_http_origin(server_args.host, server_args.port)}{server_args.path}",
            )
            del http_auth_value  # The verifier now holds only its digest.
        else:
            server = build_server()
        collect_garbage_seldom()
        _record_mcp_event(
            event_type="mcp.server_start",
            action="server.start",
            tool_name="server.start",
            tool_family="server",
            result="ok",
            duration_ms=0,
            execution_mode=server_args.transport,
        )
        refresh_update_cache_async()
    except ModuleNotFoundError as e:
        sys.stderr.write("MCP dependency is missing. Reinstall or upgrade the gms-mcp package.\n")
        if expose_host_diagnostics_from_environment():
            sys.stderr.write(f"Details: {e}\n")
        return 1
    except ServerConfigurationError as exc:
        # Configuration messages name only environment settings, never host paths.
        sys.stderr.write(f"MCP server could not start because its configuration is invalid: {exc}\n")
        return 2
    except Exception as exc:
        no_project = isinstance(exc, FileNotFoundError)
        if no_project:
            sys.stderr.write(
                "No GameMaker project was found from the folder this MCP server was started in, "
                "so it has no GameMaker tools to offer.\n"
            )
        else:
            sys.stderr.write(
                "MCP server has no GameMaker tools to offer because its approved GameMaker project is unsafe.\n"
                "Run `gms-mcp doctor` from the workspace to see which entry is unsafe and how to fix it.\n"
            )
        if expose_host_diagnostics_from_environment():
            sys.stderr.write(f"Details: {exc}\n")
        if server_args.transport != "stdio":
            return 1
        # Stay connected with the one tool that explains this, rather than vanish.
        try:
            server = build_unavailable_server(_NO_PROJECT_REASON if no_project else _UNSAFE_PROJECT_REASON)
        except Exception:
            return 1
        server_unavailable = True

    root_notice = None if server_unavailable else configured_project_root()[1]
    if root_notice:
        sys.stderr.write(f"[gms-mcp] {root_notice}\n")

    try:
        if server_args.transport == "stdio":
            threads_before = set(threading.enumerate())
            _watch_for_departed_client()
            _leave_when_told_to_terminate()
            try:
                server.run()
            except BaseException:
                # Interrupted (Ctrl-C) or failed: still not a reason to leave a compiler behind.
                _stop_builds_nobody_can_follow()
                raise
            _leave_after_client_disconnect(threads_before)
        else:
            server.run(
                "streamable-http",
                host=server_args.host,
                port=server_args.port,
                streamable_http_path=server_args.path,
                stateless_http=True,
                max_request_body_size=_HTTP_MAX_REQUEST_BODY_BYTES,
                transport_security=_http_transport_security(server_args.host, server_args.port),
            )
        return 0
    except Exception as exc:
        sys.stderr.write("MCP server stopped after an internal error; host details were withheld.\n")
        if expose_host_diagnostics_from_environment():
            sys.stderr.write(f"Details: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(list(sys.argv[1:])))
