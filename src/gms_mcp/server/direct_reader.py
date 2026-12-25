"""One worker process kept for the handlers that only read the project.

A disposable worker spends most of a small read starting Python, and forgets what it learned about
thousands of unchanged files. The kept one answers the same requests the same way, one at a time.
It is only a shortcut: whenever it is busy, gone or gives no answer, the caller runs the request in
a disposable worker, which a read allows.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

# Each of these returns what it found and writes nothing to the project, unless asked to fix it.
READ_ONLY_HANDLERS = frozenset(
    {
        ("gms_helpers.commands.diagnostics_commands", "handle_diagnostics"),
        ("gms_helpers.commands.event_commands", "handle_event_list"),
        ("gms_helpers.commands.event_commands", "handle_event_validate"),
        ("gms_helpers.commands.maintenance_commands", "handle_maintenance_lint"),
        ("gms_helpers.commands.maintenance_commands", "handle_maintenance_list_orphans"),
        ("gms_helpers.commands.maintenance_commands", "handle_maintenance_validate_json"),
        ("gms_helpers.commands.maintenance_commands", "handle_maintenance_validate_paths"),
        ("gms_helpers.commands.room_commands", "handle_room_instance_list"),
        ("gms_helpers.commands.room_commands", "handle_room_layer_list"),
        ("gms_helpers.commands.room_commands", "handle_room_list"),
        ("gms_helpers.commands.sprite_commands", "handle_sprite_frame_count"),
        ("gms_helpers.commands.symbol_commands", "handle_find_definition"),
        ("gms_helpers.commands.symbol_commands", "handle_find_references"),
        ("gms_helpers.commands.symbol_commands", "handle_list_symbols"),
    }
)


def only_reads(module_name: str, qualname: str, args: argparse.Namespace) -> bool:
    """Whether this call is one of the reads that the kept process may answer."""
    if (module_name, qualname) not in READ_ONLY_HANDLERS:
        return False
    from gms_helpers.operation_policy import is_project_mutation

    return not is_project_mutation(qualname.removeprefix("handle_").replace("_", "-"), args)


class DirectReader:
    """The kept worker process and the one request it may be answering."""

    def __init__(self) -> None:
        self._busy = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._environment: dict[str, str] = {}
        self._answers: queue.SimpleQueue[bytes] = queue.SimpleQueue()

    @contextlib.contextmanager
    def request(self, command: list[str], environment: dict[str, str], request: dict[str, Any]):
        """Yield the process and a ``wait(seconds)`` for its answer, or None when it cannot take it.

        ``wait`` gives the answer, None when the time is up, and an empty answer from a process that
        ended. A caller that leaves without an answer stops the process.
        """
        if not self._busy.acquire(blocking=False):
            yield None
            return
        answered = False
        try:
            process = self._start(command, environment)
            if process is None or not self._send(process, request):
                yield None
                return

            def wait(seconds: float | None) -> bytes | None:
                nonlocal answered
                try:
                    answer = self._answers.get(timeout=seconds)
                except queue.Empty:
                    return None
                answered = bool(answer)
                return answer

            yield process, wait
        finally:
            if not answered:
                self._stop()
            self._busy.release()

    def _start(self, command: list[str], environment: dict[str, str]) -> subprocess.Popen[bytes] | None:
        process = self._process
        if process is not None and process.poll() is None and self._environment == environment:
            return process
        self._stop()
        try:
            process = subprocess.Popen(
                command,
                # Never the project, which Windows would refuse to move or delete meanwhile.
                cwd=Path(__file__).resolve().parent,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) if os.name == "nt" else 0),
            )
        except OSError:
            return None
        self._process, self._environment = process, environment
        self._answers = queue.SimpleQueue()
        threading.Thread(
            target=self._read_answers, args=(process, self._answers), name="gms-mcp-reader", daemon=True
        ).start()
        return process

    @staticmethod
    def _read_answers(process: subprocess.Popen[bytes], answers: queue.SimpleQueue[bytes]) -> None:
        assert process.stdout is not None
        with contextlib.suppress(OSError, ValueError):
            for line in process.stdout:
                answers.put(line)
        answers.put(b"")

    @staticmethod
    def _send(process: subprocess.Popen[bytes], request: dict[str, Any]) -> bool:
        assert process.stdin is not None
        try:
            process.stdin.write(json.dumps(request).encode("ascii") + b"\n")
            process.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        # At the end of its input an idle worker leaves by itself.
        with contextlib.suppress(OSError, ValueError):
            if process.stdin is not None:
                process.stdin.close()
        if process.poll() is None:
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)

    def close(self) -> None:
        if self._busy.acquire(timeout=1):
            try:
                self._stop()
            finally:
                self._busy.release()


READER = DirectReader()
atexit.register(READER.close)

# ---------------------------------------------------------------------------
# In the worker process
# ---------------------------------------------------------------------------

# Long enough to stay for the next question of a session, short enough not to linger after it.
_IDLE_SECONDS = 300.0


def serve(run_request: Callable[[dict[str, Any]], dict[str, Any]]) -> int:
    """Answer one JSON request per line until the input ends or none has come for a while."""
    from gms_helpers.path_safety import keep_project_listing

    # Only answers may reach the pipe, whatever a library or a child process prints.
    requests = os.fdopen(os.dup(0), "rb")
    answers = os.fdopen(os.dup(1), "wb")
    nowhere = os.open(os.devnull, os.O_RDWR)
    os.dup2(nowhere, 0)
    os.dup2(nowhere, 1)
    sys.stdin = open(os.devnull, encoding="utf-8")

    waiting_since: list[float | None] = [time.monotonic()]

    def leave_when_idle() -> None:
        while True:
            since = waiting_since[0]
            remaining = _IDLE_SECONDS if since is None else since + _IDLE_SECONDS - time.monotonic()
            if remaining <= 0:
                os._exit(0)
            time.sleep(max(remaining, 1.0))

    threading.Thread(target=leave_when_idle, daemon=True).start()
    for line in requests:
        waiting_since[0] = None
        request = json.loads(line)
        keep_project_listing(Path(request["project_root"]))
        answers.write(json.dumps(run_request(request)).encode("ascii") + b"\n")
        answers.flush()
        waiting_since[0] = time.monotonic()
    return 0
