"""Stable, versioned machine-readable JSON output contract for the ``gms`` CLI."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Dict, List

from .exceptions import GMSError
from .operation_policy import operation_succeeded
from .results import ErrorInfo, OperationResult

CLI_JSON_SCHEMA_VERSION = "1.0"


def _to_jsonable(value: Any) -> Any:
    """Recursively convert helper return values into JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, OperationResult):
        return _to_jsonable(value.to_dict())
    if isinstance(value, ErrorInfo):
        return _to_jsonable(value.to_dict())
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_jsonable(value.to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return _to_jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(item) for item in value]
    return str(value)


def _normalize_error_dict(
    raw_error: Any,
    *,
    default_code: str,
    default_type: str,
    default_message: str,
) -> Dict[str, Any]:
    if isinstance(raw_error, ErrorInfo):
        raw_error = raw_error.to_dict()
    if isinstance(raw_error, dict):
        return {
            "code": str(raw_error.get("code") or default_code),
            "type": str(raw_error.get("type") or default_type),
            "message": str(raw_error.get("message") or default_message),
            "details": _to_jsonable(raw_error.get("details") or {}),
        }
    if raw_error:
        return {
            "code": default_code,
            "type": default_type,
            "message": str(raw_error),
            "details": {},
        }
    return {
        "code": default_code,
        "type": default_type,
        "message": default_message,
        "details": {},
    }


def _extract_warnings(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if value:
        return [str(value)]
    return []


def build_cli_json_envelope(
    *,
    command: str,
    result: Any = None,
    ok: bool | None = None,
    exit_code: int | None = None,
    message: str | None = None,
    error: Any = None,
    warnings: List[str] | None = None,
    stdout: str = "",
    stderr: str = "",
) -> Dict[str, Any]:
    """Build a schema v1.0 JSON envelope for any ``gms`` CLI invocation."""
    resolved_ok = operation_succeeded(result) if ok is None else bool(ok)
    resolved_warnings: List[str] = list(warnings or [])
    resolved_data: Dict[str, Any] = {}
    resolved_message = message
    resolved_error = error
    resolved_exit_code = exit_code

    if isinstance(result, OperationResult):
        result_dict = _to_jsonable(result.to_dict())
        resolved_warnings.extend(_extract_warnings(result.warnings))
        if resolved_message is None and result.message:
            resolved_message = str(result.message)
        if resolved_error is None and result.error is not None:
            resolved_error = result.error
        if resolved_exit_code is None and getattr(result, "exit_code", None) is not None:
            resolved_exit_code = int(getattr(result, "exit_code"))
        extra_fields = {
            k: v
            for k, v in result_dict.items()
            if k not in {"ok", "success", "message", "warnings", "error", "data"} and v is not None
        }
        base_data = result_dict.get("data") if isinstance(result_dict.get("data"), dict) else {}
        resolved_data = {**extra_fields, **base_data}
    elif isinstance(result, dict):
        result_dict = _to_jsonable(result)
        resolved_warnings.extend(_extract_warnings(result_dict.get("warnings")))
        if resolved_message is None and result_dict.get("message"):
            resolved_message = str(result_dict["message"])
        if resolved_error is None and result_dict.get("error") is not None:
            resolved_error = result_dict["error"]
        if resolved_exit_code is None and isinstance(result_dict.get("exit_code"), int):
            resolved_exit_code = result_dict["exit_code"]
        if isinstance(result_dict.get("data"), dict):
            extra = {
                k: v
                for k, v in result_dict.items()
                if k not in {"ok", "success", "message", "warnings", "error", "data"}
            }
            resolved_data = {**extra, **result_dict["data"]}
        else:
            resolved_data = {k: v for k, v in result_dict.items() if k not in {"ok", "success", "warnings", "error"}}
    elif isinstance(result, list):
        items = _to_jsonable(result)
        resolved_data = {"items": items, "count": len(items)}
    elif result is not None and not isinstance(result, bool):
        resolved_data = {"value": _to_jsonable(result)}

    if resolved_exit_code is None:
        resolved_exit_code = 0 if resolved_ok else 1

    if not resolved_message:
        if resolved_ok:
            resolved_message = f"{command} completed."
        elif isinstance(resolved_error, dict) and resolved_error.get("message"):
            resolved_message = str(resolved_error["message"])
        elif isinstance(resolved_error, ErrorInfo):
            resolved_message = resolved_error.message
        elif resolved_error:
            resolved_message = str(resolved_error)
        else:
            resolved_message = f"{command} failed."

    error_payload: Dict[str, Any] | None = None
    if not resolved_ok:
        error_payload = _normalize_error_dict(
            resolved_error,
            default_code="command_failed",
            default_type="cli_error",
            default_message=resolved_message,
        )

    return {
        "schema_version": CLI_JSON_SCHEMA_VERSION,
        "ok": resolved_ok,
        "command": command,
        "exit_code": resolved_exit_code,
        "message": resolved_message,
        "data": resolved_data,
        "warnings": resolved_warnings,
        "error": error_payload,
        "stdout": stdout,
        "stderr": stderr,
    }


def build_cli_exception_envelope(
    *,
    command: str,
    exc: BaseException,
    stdout: str = "",
    stderr: str = "",
) -> Dict[str, Any]:
    """Build a schema v1.0 JSON error envelope from an exception."""
    if isinstance(exc, GMSError):
        code = getattr(exc, "code", None) or type(exc).__name__.lower()
        return build_cli_json_envelope(
            command=command,
            ok=False,
            exit_code=int(getattr(exc, "exit_code", 1) or 1),
            message=exc.message,
            error={
                "code": str(code),
                "type": type(exc).__name__,
                "message": exc.message,
                "details": _to_jsonable(getattr(exc, "details", {}) or {}),
            },
            stdout=stdout,
            stderr=stderr,
        )
    if isinstance(exc, KeyboardInterrupt):
        return build_cli_json_envelope(
            command=command,
            ok=False,
            exit_code=130,
            message="Operation cancelled by user",
            error={
                "code": "cancelled",
                "type": "KeyboardInterrupt",
                "message": "Operation cancelled by user",
                "details": {},
            },
            stdout=stdout,
            stderr=stderr,
        )
    return build_cli_json_envelope(
        command=command,
        ok=False,
        exit_code=1,
        message=str(exc),
        error={
            "code": "unexpected_error",
            "type": type(exc).__name__,
            "message": str(exc),
            "details": {},
        },
        stdout=stdout,
        stderr=stderr,
    )


def emit_cli_json(envelope: Dict[str, Any], *, stream: Any = None) -> None:
    """Serialize and write a CLI JSON envelope to stdout."""
    text = json.dumps(envelope, indent=2, ensure_ascii=False)
    if stream is None:
        print(text)
    else:
        stream.write(text + "\n")
        stream.flush()
