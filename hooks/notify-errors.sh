#!/bin/bash
# Hook: notify-errors
# Triggers: After gm_run, gm_compile, gm_snapshot_compile, gm_test_run, gm_build_status, or gm_game_start fails.
# Emits Claude Code hookSpecificOutput.additionalContext JSON so failures reach the model cleanly.

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
else
    exit 0
fi

exec "$PYTHON_BIN" -c '
import json
import re
import sys

FAILURE_STATUSES = {
    "BUILD_FAILED",
    "TEST_FAILED",
    "TEST_TIMEOUT",
    "GAME_EXITED",
    "FAILED",
    "ERROR",
}
ERROR_LINE_RE = re.compile(r"(\.gml:\d+|\berror\b|\bfailed\b|compile error|exception)", re.IGNORECASE)


def parse_maybe_json(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except Exception:
                return value
    return value


def unwrap_result_dict(obj):
    if isinstance(obj, dict) and isinstance(obj.get("result"), dict) and "ok" not in obj and "status" not in obj:
        return obj["result"]
    return obj


def extract_response_dict(payload):
    raw = payload.get("tool_response")
    parsed = parse_maybe_json(raw)
    if isinstance(parsed, dict):
        if isinstance(parsed.get("structuredContent"), dict):
            return unwrap_result_dict(parsed["structuredContent"])
        content = parsed.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    inner = parse_maybe_json(block["text"])
                    if isinstance(inner, dict):
                        return unwrap_result_dict(inner)
        return unwrap_result_dict(parsed)
    if isinstance(parsed, list):
        for block in parsed:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                inner = parse_maybe_json(block["text"])
                if isinstance(inner, dict):
                    return unwrap_result_dict(inner)
    return {}


def add_line(lines, seen, text):
    clean = " ".join(str(text).strip().split())
    if not clean or clean in seen:
        return
    seen.add(clean)
    lines.append(clean)


def collect_error_lines(payload, response):
    lines = []
    seen = set()

    for field_name in ("error_locations", "errors"):
        raw_errors = response.get(field_name)
        if isinstance(raw_errors, list):
            for entry in raw_errors:
                if isinstance(entry, dict):
                    location = entry.get("file") or entry.get("script") or entry.get("path") or ""
                    line_no = entry.get("line")
                    msg = entry.get("message") or entry.get("error") or ""
                    if location and line_no is not None:
                        prefix = f"{location}:{line_no}"
                    elif location:
                        prefix = str(location)
                    else:
                        prefix = ""
                    if prefix and msg:
                        add_line(lines, seen, f"{prefix}: {msg}")
                    elif msg or prefix:
                        add_line(lines, seen, msg or prefix)
                elif entry:
                    add_line(lines, seen, entry)

    runtime_errors = response.get("runtime_errors")
    if isinstance(runtime_errors, list):
        for entry in runtime_errors:
            for subline in str(entry).splitlines():
                if subline.strip():
                    add_line(lines, seen, subline)

    for source in (payload, response):
        err = source.get("error")
        if isinstance(err, dict):
            add_line(lines, seen, err.get("message") or err.get("code") or "")
        elif isinstance(err, str) and err.strip():
            add_line(lines, seen, err)
        msg = source.get("message")
        if isinstance(msg, str) and msg.strip():
            add_line(lines, seen, msg)

    log_tail = response.get("log_tail")
    if isinstance(log_tail, list):
        for entry in log_tail:
            text = str(entry)
            if ERROR_LINE_RE.search(text):
                add_line(lines, seen, text)

    for key in ("stderr", "stdout"):
        blob = response.get(key)
        if isinstance(blob, str) and blob.strip():
            for raw_line in blob.splitlines():
                if ERROR_LINE_RE.search(raw_line):
                    add_line(lines, seen, raw_line)

    return lines[:10]


def main():
    raw_stdin = sys.stdin.read()
    if not raw_stdin.strip():
        return
    try:
        payload = json.loads(raw_stdin)
    except Exception:
        return
    if not isinstance(payload, dict):
        return

    event_name = str(payload.get("hook_event_name") or "PostToolUse")
    if event_name not in {"PostToolUse", "PostToolUseFailure"}:
        event_name = "PostToolUse"

    tool_name = str(payload.get("tool_name") or "")
    short_tool = tool_name.split("__")[-1] if "__" in tool_name else tool_name
    response = extract_response_dict(payload)
    status = str(response.get("status") or "").strip().upper()

    is_failure = (
        event_name == "PostToolUseFailure"
        or response.get("ok") is False
        or response.get("success") is False
        or status in FAILURE_STATUSES
        or bool(payload.get("error"))
        or bool(response.get("error"))
    )
    if not is_failure:
        return

    details = collect_error_lines(payload, response)
    joined = ", ".join(p for p in (short_tool, status) if p)
    suffix = f" ({joined})" if joined else ""
    body_lines = [f"[gms-mcp] Compile issues detected{suffix}:"]
    for item in details:
        body_lines.append(f"  {item}")

    output = {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": "\n".join(body_lines),
        }
    }
    sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")


main()
'
