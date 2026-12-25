"""Regular-expression matching with a hard time limit for caller-supplied patterns.

Python's ``re`` engine backtracks, so a valid pattern such as ``(a+)+$`` can take exponential time.
Alternation backtracks too: ``(a|a)`` repeated twenty times explores a million paths per position
without a single quantifier. Patterns that contain repetition or alternation run in an isolated child
interpreter that is killed at the deadline; patterns with neither match in linear time and run in-process.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from typing import Any

MAX_PATTERN_LENGTH = 1000
DEFAULT_TIMEOUT_SECONDS = 5.0

# Repetition or alternation, the two sources of backtracking (escaped characters included, conservatively).
_BACKTRACKING = re.compile(r"[*+?{|]")

_CHILD_SOURCE = """
import json, re, sys
request = json.load(sys.stdin)
prog = re.compile(request["pattern"], request["flags"])
limit = request["max_matches"]
found = []
for index, text in enumerate(request["texts"]):
    match = prog.search(text)
    if match:
        found.append([index, match.group(0)])
        if limit is not None and len(found) >= limit:
            break
json.dump(found, sys.stdout)
"""


_FILES_CHILD_SOURCE = """
import json, re, sys
request = json.load(sys.stdin)
prog = re.compile(request["pattern"], request["flags"])
limit = request["max_matches"]
found = []
for index, path in enumerate(request["paths"]):
    if len(found) >= limit:
        break
    try:
        with open(path, encoding="utf-8", errors="ignore") as handle:
            for number, line in enumerate(handle, 1):
                match = prog.search(line)
                if match:
                    found.append([index, number, match.group(0), line])
                    if len(found) >= limit:
                        break
    except OSError:
        continue
json.dump(found, sys.stdout)
"""


class RegexTimeoutError(ValueError):
    """Raised when a pattern does not finish matching before the deadline."""


def compile_pattern(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """Validate a caller-supplied pattern; raises ``re.error`` or ``ValueError``."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f"Regular expression is longer than {MAX_PATTERN_LENGTH} characters.")
    return re.compile(pattern, flags)


def search_many(
    pattern: str,
    texts: Sequence[str],
    *,
    flags: int = 0,
    max_matches: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[tuple[int, str]]:
    """Return ``(index, matched_text)`` for each text the pattern matches, in order.

    Stops after ``max_matches`` matches. Raises ``RegexTimeoutError`` when matching exceeds ``timeout``.
    """
    prog = compile_pattern(pattern, flags)
    if not _BACKTRACKING.search(pattern):
        found: list[tuple[int, str]] = []
        for index, text in enumerate(texts):
            match = prog.search(text)
            if match:
                found.append((index, match.group(0)))
                if max_matches is not None and len(found) >= max_matches:
                    break
        return found

    request = {"pattern": pattern, "flags": flags, "max_matches": max_matches, "texts": list(texts)}
    return [(int(index), str(text)) for index, text in _run_child(_CHILD_SOURCE, request, timeout)]


def search_file_lines(
    pattern: str,
    paths: Sequence[str],
    *,
    literal: bool = False,
    flags: int = 0,
    max_matches: int,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[tuple[int, int, str, str]]:
    """Return ``(path index, line number, matched text, line)`` for the first ``max_matches`` matching lines.

    A ``literal`` pattern is plain text, which rules out most files without splitting them into lines.
    """
    source = re.escape(pattern) if literal else pattern
    prog = compile_pattern(source, flags)
    if not literal and _BACKTRACKING.search(source):
        request = {"pattern": source, "flags": flags, "max_matches": max_matches, "paths": list(paths)}
        return [
            (int(index), int(number), str(matched), str(line))
            for index, number, matched, line in _run_child(_FILES_CHILD_SOURCE, request, timeout)
        ]

    ignore_case = bool(flags & re.IGNORECASE)
    # A line's end is translated before it is matched, so text naming one cannot be looked for in raw bytes.
    screened = literal and "\n" not in pattern and "\r" not in pattern
    needle = (pattern.lower() if ignore_case else pattern).encode() if screened and pattern.isascii() else None
    found: list[tuple[int, int, str, str]] = []
    for index, path in enumerate(paths):
        if len(found) >= max_matches:
            break
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        # Case folding outside ASCII is left to the regular expression ("k" also matches the Kelvin sign).
        if needle is not None and (data.isascii() or not ignore_case):
            if needle not in (data.lower() if ignore_case else data):
                continue
        text = data.decode("utf-8", errors="ignore")
        if screened and prog.search(text) is None:
            continue
        for number, line in enumerate(io.StringIO(text, newline=None), 1):
            match = prog.search(line)
            if match:
                found.append((index, number, match.group(0), line))
                if len(found) >= max_matches:
                    break
    return found


def _run_child(source: str, request: dict[str, Any], timeout: float) -> list[Any]:
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-c", source],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            cwd=tempfile.gettempdir(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RegexTimeoutError(
            f"Regular expression took longer than {timeout:g} seconds; simplify nested repetition such as (a+)+."
        ) from exc
    if completed.returncode != 0:
        raise RuntimeError(f"Regular-expression worker failed: {completed.stderr.strip()[-500:]}")
    return json.loads(completed.stdout)
