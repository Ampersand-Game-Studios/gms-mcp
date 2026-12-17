#!/bin/bash
# Hook: notify-errors
# Triggers: After gm_run, gm_compile, gm_snapshot_compile, gm_test_run, gm_build_status, or gm_game_start fails.
# Emits Claude Code hookSpecificOutput.additionalContext JSON so failures reach the model cleanly.
# Python runs isolated (-I) so modules in the session folder (the GameMaker project) are never imported.

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
else
    exit 0
fi

exec "$PYTHON_BIN" -I -c '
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
GML_LOC_RE = re.compile(r"\.gml:\d+")
GENERIC_EXIT_RE = re.compile(r"^Process exited with code \d+\.?$", re.IGNORECASE)
COMPILED_UNIT_RE = re.compile(
    r"gml_(?P<kind>GlobalScript|Object)_(?P<name>[A-Za-z0-9_]+)\((?P<line>\d+)\)\s*:\s*(?P<message>.*)"
)
OBJECT_EVENT_UNIT_RE = re.compile(
    r"^(?P<object>.+)_(?P<event>PreCreate|Create|Destroy|CleanUp|Alarm|Step|Collision|Keyboard|KeyPress|KeyRelease|"
    r"Mouse|Gesture|Other|Draw)_(?P<number>[A-Za-z0-9_]+)$"
)
COMPILE_TOOLS = {"gm_compile", "gm_snapshot_compile", "gm_build_status"}
TEST_TOOLS = {"gm_test_run"}


def parse_compiled_unit_key(text):
    match = COMPILED_UNIT_RE.search(str(text))
    if match is None:
        return None
    name = match.group("name")
    if match.group("kind") == "GlobalScript":
        relative = f"scripts/{name}/{name}.gml"
    else:
        event = OBJECT_EVENT_UNIT_RE.match(name)
        if event is None:
            return None
        obj = event.group("object")
        ev = event.group("event")
        num = event.group("number")
        relative = f"objects/{obj}/{ev}_{num}.gml"
    return (relative, int(match.group("line")) + 1, normalize_line(match.group("message")))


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


def normalize_line(text):
    clean = " ".join(str(text).strip().split())
    if clean.startswith("[ERROR] "):
        clean = clean[len("[ERROR] "):].strip()
    return clean


def add_line(lines, seen, text):
    clean = normalize_line(text)
    if not clean or clean in seen:
        return False
    seen.add(clean)
    lines.append(clean)
    return True


def add_error_entries(lines, seen, raw_errors, located_keys=None, skip_located=False):
    added = 0
    if not isinstance(raw_errors, list):
        return 0
    for entry in raw_errors:
        if isinstance(entry, dict):
            location = entry.get("file") or entry.get("script") or entry.get("path") or ""
            line_no = entry.get("line")
            msg = entry.get("message") or entry.get("error") or ""
            if located_keys is not None and location and line_no is not None and msg:
                try:
                    located_keys.add((str(location), int(line_no), normalize_line(msg)))
                except (TypeError, ValueError):
                    pass
            if location and line_no is not None:
                prefix = f"{location}:{line_no}"
            elif location:
                prefix = str(location)
            else:
                prefix = ""
            if prefix and msg:
                if add_line(lines, seen, f"{prefix}: {msg}"):
                    added += 1
            elif msg or prefix:
                if add_line(lines, seen, msg or prefix):
                    added += 1
        elif entry:
            if skip_located and located_keys:
                key = parse_compiled_unit_key(entry)
                if key is not None and key in located_keys:
                    continue
            if add_line(lines, seen, entry):
                added += 1
    return added


def collect_error_lines(payload, response):
    lines = []
    seen = set()
    located_keys = set()
    data = response.get("data") if isinstance(response.get("data"), dict) else {}

    structured_count = add_error_entries(lines, seen, response.get("error_locations"), located_keys=located_keys)
    if not structured_count and data:
        structured_count = add_error_entries(lines, seen, data.get("error_locations"), located_keys=located_keys)

    # Always inspect raw errors, suppressing only those already represented in error_locations.
    add_error_entries(lines, seen, response.get("errors"), located_keys=located_keys, skip_located=True)
    if data:
        add_error_entries(lines, seen, data.get("errors"), located_keys=located_keys, skip_located=True)

    runtime_errors = response.get("runtime_errors")
    if isinstance(runtime_errors, list):
        for entry in runtime_errors:
            for subline in str(entry).splitlines():
                if subline.strip():
                    add_line(lines, seen, subline)

    if not structured_count:
        blob_lines = []
        log_tail = response.get("log_tail")
        if isinstance(log_tail, list):
            for entry in log_tail:
                text = str(entry)
                if ERROR_LINE_RE.search(text):
                    blob_lines.append(text)
        for key in ("stderr", "stdout"):
            blob = response.get(key)
            if isinstance(blob, str) and blob.strip():
                for raw_line in blob.splitlines():
                    if ERROR_LINE_RE.search(raw_line):
                        blob_lines.append(raw_line)
        gml_lines = [line for line in blob_lines if GML_LOC_RE.search(line)]
        other_lines = [line for line in blob_lines if not GML_LOC_RE.search(line)]
        for line in gml_lines:
            add_line(lines, seen, line)
            parts = normalize_line(line).split(":", 2)
            if len(parts) == 3 and parts[1].strip().isdigit():
                located_keys.add((parts[0].strip(), int(parts[1].strip()), normalize_line(parts[2])))
        for line in other_lines:
            key = parse_compiled_unit_key(line)
            if key is not None and key in located_keys:
                continue
            add_line(lines, seen, line)

    trailing_messages = []
    for source in (payload, response):
        err = source.get("error")
        if isinstance(err, dict):
            trailing_messages.append(err.get("message") or err.get("code") or "")
        elif isinstance(err, str) and err.strip():
            trailing_messages.append(err)
        msg = source.get("message")
        if isinstance(msg, str) and msg.strip():
            trailing_messages.append(msg)

    summary_lines = []
    for text in trailing_messages:
        clean = normalize_line(text)
        if not clean or clean in seen:
            continue
        if lines and GENERIC_EXIT_RE.match(clean):
            continue
        seen.add(clean)
        summary_lines.append(clean)

    overflow = max(0, len(lines) - 10)
    return lines[:10], overflow, summary_lines


def header_label(short_tool, status):
    if status == "BUILD_FAILED":
        return "Compile issues detected"
    if status in {"TEST_FAILED", "TEST_TIMEOUT"}:
        return "Test issues detected"
    if status == "GAME_EXITED":
        return "Run issues detected"
    if short_tool in COMPILE_TOOLS:
        return "Compile issues detected"
    if short_tool in TEST_TOOLS:
        return "Test issues detected"
    return "Run issues detected"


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

    details, overflow, summary_lines = collect_error_lines(payload, response)
    joined = ", ".join(p for p in (short_tool, status) if p)
    suffix = f" ({joined})" if joined else ""
    body_lines = [f"[gms-mcp] {header_label(short_tool, status)}{suffix}:"]
    for item in details:
        body_lines.append(f"  {item}")
    if overflow > 0:
        body_lines.append(f"  ... (+{overflow} more)")
    for item in summary_lines:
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
