"""One worker process kept for typed handlers.

A disposable worker spends most of a small call starting Python, and forgets what it learned about
thousands of unchanged files. The kept one answers the same requests the same way, one at a time.
It is only a shortcut: whenever it is busy or gone, the caller runs the request in a disposable
worker. It says when it has taken a request, so one that may have changed something is never run twice.
"""

from __future__ import annotations

import atexit
import contextlib
import gc
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator


def collect_garbage_seldom() -> None:
    """Spare a long-lived process from walking all it remembers of a project whenever it allocates."""
    gc.collect()
    gc.freeze()
    gc.set_threshold(50_000, 20, 100)


# What the worker writes, on a line of its own, once it has taken a request and before it runs it.
_TAKEN = b"taken\n"


class KeptCall:
    """One request handed to the kept process."""

    def __init__(self, process: subprocess.Popen[bytes], lines: queue.SimpleQueue[bytes]):
        self.process = process
        self.taken = False
        self.answered = False
        self._lines = lines

    def wait(self, seconds: float | None) -> bytes | None:
        """The answer, None when the time is up, or an empty answer from a process that ended."""
        deadline = None if seconds is None else time.monotonic() + seconds
        while True:
            try:
                line = self._lines.get(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return None
            if line != _TAKEN:
                self.answered = bool(line)
                return line
            self.taken = True


class KeptWorker:
    """The kept worker process and the one request it may be answering."""

    def __init__(self) -> None:
        self._busy = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._environment: dict[str, str] = {}
        self._answers: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        # How far the process has followed this one's listing of a project; it says so itself when it has not.
        self.follows: dict[Path, tuple[str, int]] = {}

    @contextlib.contextmanager
    def request(
        self, command: list[str], environment: dict[str, str], request: dict[str, Any]
    ) -> Iterator[KeptCall | None]:
        """Yield the call that was handed over, or None when the process cannot take one now.

        A caller that leaves without an answer stops the process.
        """
        if not self._busy.acquire(blocking=False):
            yield None
            return
        call = None
        try:
            process = self._start(command, environment)
            if process is not None and self._send(process, request):
                call = KeptCall(process, self._answers)
            yield call
        finally:
            if call is None or not call.answered:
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
            target=self._read_answers, args=(process, self._answers), name="gms-mcp-kept-worker", daemon=True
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


WORKER = KeptWorker()
atexit.register(WORKER.close)

# ---------------------------------------------------------------------------
# In the worker process
# ---------------------------------------------------------------------------

# Long enough to stay for the next question of a session, short enough not to linger after it.
_IDLE_SECONDS = 300.0


def serve(run_request: Callable[[dict[str, Any]], dict[str, Any]]) -> int:
    """Answer one JSON request per line until the input ends or none has come for a while."""
    from gms_helpers.exceptions import GMSError
    from gms_helpers.path_safety import follow_listing, keep_project_listing, one_look

    # Only answers may reach the pipe, whatever a library or a child process prints.
    requests = os.fdopen(os.dup(0), "rb")
    answers = os.fdopen(os.dup(1), "wb")
    nowhere = os.open(os.devnull, os.O_RDWR)
    os.dup2(nowhere, 0)
    os.dup2(nowhere, 1)
    sys.stdin = open(os.devnull, encoding="utf-8")

    collect_garbage_seldom()
    # Held while a request is answered, so the process never leaves with one in its hands.
    answering = threading.Lock()
    idle_since = time.monotonic()

    def leave_when_idle() -> None:
        while True:
            with answering:
                remaining = idle_since + _IDLE_SECONDS - time.monotonic()
                if remaining <= 0:
                    os._exit(0)
            time.sleep(max(remaining, 1.0))

    threading.Thread(target=leave_when_idle, daemon=True).start()
    for line in requests:
        with answering:
            answers.write(_TAKEN)
            answers.flush()
            request = json.loads(line)
            with _environment_of(request.pop("environment")), one_look():
                listing, project = request.pop("listing"), Path(request["project_root"])
                # Only a head start: a project it cannot list is the handler's to report.
                with contextlib.suppress(OSError, GMSError):
                    if listing is not None:
                        follow_listing(project, listing)
                    else:
                        keep_project_listing(project)
                answer = run_request(request)
            answers.write(json.dumps(answer).encode("ascii") + b"\n")
            answers.flush()
            idle_since = time.monotonic()
    return 0


@contextlib.contextmanager
def _environment_of(request_environment: dict[str, str]) -> Iterator[None]:
    """The process's environment with what belongs to this request, put back afterwards."""
    before = dict(os.environ)
    os.environ.update(request_environment)
    try:
        yield
    finally:
        for name in os.environ.keys() - before.keys():
            del os.environ[name]
        for name, value in before.items():
            if os.environ.get(name) != value:
                os.environ[name] = value
