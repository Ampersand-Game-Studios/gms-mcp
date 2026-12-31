from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
from calendar import timegm
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import Any, TypedDict

from gms_helpers.http_limits import BodylessRedirects, read_limited
from gms_helpers.operation_policy import read_only_mode_enabled

logger = logging.getLogger(__name__)

PACKAGE_NAME = "gms-mcp"
PACKAGE_HOME_DIR = ".gms-mcp"
DOCTOR_CACHE_SUBDIR = "doctor"
UPDATE_STATUS_FILE = "update_status.json"
CACHE_TTL_SECONDS = 24 * 60 * 60
NOTIFY_TTL_SECONDS = 24 * 60 * 60
REQUEST_TIMEOUT_SECONDS = 3
# Release metadata is a few hundred KB; a larger reply is refused instead of buffered.
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
FAILURE_BACKOFF_SECONDS = 60 * 60
UPDATE_CHECK_DISABLE_ENV = "GMS_MCP_DISABLE_UPDATE_CHECK"
_TRUE_VALUES = {"1", "true", "yes", "on"}
PYPI_RELEASE_URL = "https://pypi.org/project/gms-mcp/"
GITHUB_RELEASE_URL = "https://github.com/Ampersand-Game-Studios/gms-mcp/releases/latest"
PYPI_JSON_URL = "https://pypi.org/pypi/gms-mcp/json"
GITHUB_JSON_URL = "https://api.github.com/repos/Ampersand-Game-Studios/gms-mcp/releases/latest"
# PEP 440 public version (local labels after "+" are ignored for update notices).
_PEP440_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre_l>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>\d+)?)?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>\d+)?)?
    (?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>\d+)?)?
    (?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?
    \s*$""",
    re.VERBOSE | re.IGNORECASE,
)
_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}


class _CachedUpdateState(TypedDict):
    status: str
    latest_version: str
    source: str | None
    url: str | None
    checked_at: str
    last_notified_at: str | None
    last_failure_at: str | None


# Per-process state for callers that must not write the cache file (persist=False),
# keyed by cache path so separate homes never share results.
_MEMORY_STATE: dict[Path, _CachedUpdateState] = {}
_REFRESH_LOCK = threading.Lock()
_REFRESH_IN_PROGRESS = False


@dataclass(frozen=True)
class InstallMethod:
    """Detected package installation method and its upgrade invocation."""

    method: str
    command: str
    argv: tuple[str, ...]
    editable: bool = False
    ephemeral: bool = False
    pinned_specifier: str | None = None
    tool_dir: str | None = None


def _default_python_command() -> str:
    return "python" if sys.platform.startswith("win") else "python3"


def _utc_now() -> float:
    return time.time()


def _cache_dir() -> Path:
    cache_dir = Path.home() / PACKAGE_HOME_DIR / DOCTOR_CACHE_SUBDIR
    return cache_dir


def _cache_path() -> Path:
    return _cache_dir() / UPDATE_STATUS_FILE


def _ts_to_iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _iso_to_ts(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return float(timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def _version_key(raw_version: str) -> tuple[Any, ...] | None:
    """Sort key that orders versions as PEP 440 does, or None when the text is not a version."""
    match = _PEP440_RE.match(raw_version)
    if match is None:
        return None
    release = [int(part) for part in match.group("release").split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    is_post = match.group("post_n1") is not None or match.group("post_l") is not None
    has_dev = match.group("dev_l") is not None
    if match.group("pre_l"):
        pre = (_PRE_RANK[match.group("pre_l").lower()], int(match.group("pre_n") or 0))
    elif has_dev and not is_post:
        pre = (-1, 0)  # 1.0.dev5 sorts before 1.0a1
    else:
        pre = (3, 0)  # a final release sorts after its pre-releases
    post_number = match.group("post_n1") or match.group("post_n2")
    post = (1, int(post_number or 0)) if is_post else (0, 0)
    dev = (0, int(match.group("dev_n") or 0)) if has_dev else (1, 0)
    return (int(match.group("epoch") or 0), tuple(release), pre, post, dev)


def _is_newer(candidate: str | None, current: str) -> bool:
    if not candidate:
        return False
    candidate_key = _version_key(candidate)
    current_key = _version_key(current)
    if candidate_key is None or current_key is None:
        return False
    return candidate_key > current_key


def get_current_version() -> str:
    """Get the current version of the gms-mcp package."""
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        # Fallback for development installs or if not installed via pip
        return "0.0.0"


def get_install_location() -> str:
    """Best-effort package location for doctor output."""
    try:
        location = distribution(PACKAGE_NAME).locate_file("")
        return str(Path(str(location)).resolve())
    except Exception:
        return str(Path(__file__).resolve().parents[1])


def _is_editable_install() -> bool:
    try:
        raw = distribution(PACKAGE_NAME).read_text("direct_url.json")
    except Exception:
        return False
    if not raw:
        return False
    try:
        payload = json.loads(raw)
    except Exception:
        return False
    dir_info = payload.get("dir_info") if isinstance(payload, dict) else None
    return isinstance(dir_info, dict) and bool(dir_info.get("editable"))


def _normalized_path_text(value: str | None) -> str:
    return (value or "").replace("\\", "/").lower()


def _resolved_binary_path(name: str) -> str:
    located = shutil.which(name)
    if not located:
        return ""
    try:
        return str(Path(located).resolve())
    except Exception:
        return located


def _uv_tool_dir_from_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    normalized = raw_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    lower_parts = [part.lower() for part in parts]
    for idx in range(len(lower_parts) - 2):
        if lower_parts[idx] == "uv" and lower_parts[idx + 1] == "tools":
            prefix = "/" if normalized.startswith("/") else ""
            return Path(prefix + "/".join(parts[: idx + 3]))
    return None


def _normalize_package_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _read_uv_tool_specifier(tool_dir: Path | None) -> str | None:
    """Return the version specifier for gms-mcp in a uv tool receipt, if any."""
    if tool_dir is None:
        return None
    receipt_path = tool_dir / "uv-receipt.toml"
    try:
        if not receipt_path.is_file():
            return None
        payload = tomllib.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    tool_section = payload.get("tool")
    if not isinstance(tool_section, dict):
        return None
    requirements = tool_section.get("requirements")
    if not isinstance(requirements, list):
        return None
    target = _normalize_package_name(PACKAGE_NAME)
    for req in requirements:
        if not isinstance(req, dict):
            continue
        req_name = req.get("name")
        if not isinstance(req_name, str) or _normalize_package_name(req_name) != target:
            continue
        specifier = req.get("specifier")
        if isinstance(specifier, str) and specifier.strip():
            return specifier.strip()
    return None


def detect_install_method() -> InstallMethod:
    """Detect how gms-mcp is installed for the active interpreter and how to upgrade it."""
    exe = _normalized_path_text(sys.executable)
    prefix = _normalized_path_text(sys.prefix)
    which_raw_path = shutil.which("gms-mcp") or ""
    which_resolved_path = _resolved_binary_path("gms-mcp")
    which_raw = _normalized_path_text(which_raw_path)
    which_resolved = _normalized_path_text(which_resolved_path)
    editable = _is_editable_install()

    # Check the running interpreter first so multi-Python installs upgrade the active environment.
    uv_tool_dir = _uv_tool_dir_from_path(sys.prefix) or _uv_tool_dir_from_path(sys.executable)
    if uv_tool_dir is None and sys.prefix:
        prefix_path = Path(sys.prefix)
        try:
            if (prefix_path / "uv-receipt.toml").is_file():
                uv_tool_dir = prefix_path
        except OSError:
            pass
    if "/uv/tools/" in exe or "/uv/tools/" in prefix or uv_tool_dir is not None:
        return InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", PACKAGE_NAME),
            editable=editable,
            pinned_specifier=_read_uv_tool_specifier(uv_tool_dir),
            tool_dir=str(uv_tool_dir) if uv_tool_dir is not None else None,
        )
    if "/pipx/venvs/" in exe or "/pipx/venvs/" in prefix or "/pipx/" in exe:
        return InstallMethod(
            method="pipx",
            command="pipx upgrade gms-mcp",
            argv=("pipx", "upgrade", PACKAGE_NAME),
            editable=editable,
        )
    if (
        "/uv/cache/" in exe
        or "/uv/cache/" in prefix
        or ("/uv/" in exe and ("archive-v" in exe or "environments-v" in exe))
    ):
        return InstallMethod(
            method="uvx",
            command="uvx --refresh-package gms-mcp gms-mcp",
            argv=("uvx", "--refresh-package", PACKAGE_NAME, PACKAGE_NAME),
            editable=editable,
            ephemeral=True,
        )

    # Fall back to the console script on PATH when the interpreter path itself is generic.
    if "/uv/tools/" in which_raw or "/uv/tools/" in which_resolved:
        fallback_tool_dir = _uv_tool_dir_from_path(which_resolved_path) or _uv_tool_dir_from_path(which_raw_path)
        return InstallMethod(
            method="uv-tool",
            command="uv tool upgrade gms-mcp",
            argv=("uv", "tool", "upgrade", PACKAGE_NAME),
            editable=editable,
            pinned_specifier=_read_uv_tool_specifier(fallback_tool_dir),
            tool_dir=str(fallback_tool_dir) if fallback_tool_dir is not None else None,
        )
    if "pipx" in which_raw or "pipx" in which_resolved:
        return InstallMethod(
            method="pipx",
            command="pipx upgrade gms-mcp",
            argv=("pipx", "upgrade", PACKAGE_NAME),
            editable=editable,
        )

    return InstallMethod(
        method="pip",
        command=f"{_default_python_command()} -m pip install -U gms-mcp",
        # -P keeps the caller's folder off the import path: a project's own pip.py must not run as pip.
        argv=(sys.executable, "-P", "-m", "pip", "install", "--upgrade", PACKAGE_NAME),
        editable=editable,
    )


def get_upgrade_command() -> str:
    """Return the most likely upgrade command for this install."""
    return detect_install_method().command


_opener = urllib.request.build_opener(BodylessRedirects)


def _fetch_json(url: str) -> Any:
    """Fetch JSON from ``url``, giving up after REQUEST_TIMEOUT_SECONDS of wall-clock time.

    urllib applies its timeout to each socket operation and each resolved address, so a
    host whose IPv6 addresses silently drop traffic can block for many multiples of it.
    The request runs on a daemon thread so an abandoned attempt never delays exit.
    """
    outcome: dict[str, Any] = {}

    def fetch() -> None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gms-mcp-update-checker"})
            with _opener.open(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                body = read_limited(response, MAX_RESPONSE_BYTES)
                outcome["data"] = json.loads(body.decode())
        except Exception as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=fetch, name="gms-mcp-update-check", daemon=True)
    worker.start()
    worker.join(REQUEST_TIMEOUT_SECONDS)
    if worker.is_alive():
        raise TimeoutError(f"no response within {REQUEST_TIMEOUT_SECONDS}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["data"]


def get_latest_version_pypi() -> str | None:
    """Check PyPI for the latest version of gms-mcp."""
    try:
        return _fetch_json(PYPI_JSON_URL)["info"]["version"]
    except Exception as exc:
        logger.debug("Failed to check PyPI for updates: %s", exc)
        return None


def get_latest_version_github() -> str | None:
    """Check GitHub for the latest release version of gms-mcp."""
    try:
        tag_name = _fetch_json(GITHUB_JSON_URL)["tag_name"]
        return tag_name[1:] if tag_name.startswith("v") else tag_name
    except Exception as exc:
        logger.debug("Failed to check GitHub for updates: %s", exc)
        return None


def _build_message(
    *,
    current: str,
    latest: str,
    source: str | None,
    update_available: bool,
    upgrade_command: str,
    url: str | None,
    status: str,
) -> str:
    if status == "unknown":
        return "Unable to check for updates right now."
    if update_available and source:
        suffix = f" or check {url}" if url else ""
        return (
            f"A newer version of gms-mcp is available via {source}: {latest} "
            f"(current: {current}). Update with '{upgrade_command}'{suffix}"
        )
    return "You are running the latest version of gms-mcp."


def _build_update_info(
    *,
    current: str,
    latest: str,
    source: str | None,
    url: str | None,
    status: str,
    checked_at: str | None,
    used_cache: bool,
    last_notified_at: str | None,
) -> dict[str, Any]:
    upgrade_command = get_upgrade_command()
    update_available = bool(source and _is_newer(latest, current))
    normalized_status = "unknown" if status == "unknown" else ("warn" if update_available else "ok")
    notification_due = False
    if update_available:
        if not last_notified_at:
            notification_due = True
        else:
            last_notified_ts = _iso_to_ts(last_notified_at)
            if last_notified_ts is None:
                notification_due = True
            else:
                notification_due = (_utc_now() - last_notified_ts) >= NOTIFY_TTL_SECONDS
    info = {
        "status": normalized_status,
        "update_available": update_available,
        "current_version": current,
        "latest_version": latest if latest else current,
        "source": source,
        "url": url,
        "checked_at": checked_at,
        "used_cache": used_cache,
        "last_notified_at": last_notified_at,
        "notification_due": notification_due,
        "upgrade_command": upgrade_command,
    }
    info["message"] = _build_message(
        current=current,
        latest=info["latest_version"],
        source=source,
        update_available=update_available,
        upgrade_command=upgrade_command,
        url=url,
        status=normalized_status,
    )
    return info


def _string_value(value: object, default: str) -> str:
    return value if isinstance(value, str) else default


def _optional_string_value(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _load_cached_state() -> _CachedUpdateState | None:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {
                "status": _string_value(payload.get("status"), "unknown"),
                "latest_version": _optional_string_value(payload.get("latest_version")) or "0.0.0",
                "source": _optional_string_value(payload.get("source")),
                "url": _optional_string_value(payload.get("url")),
                "checked_at": _string_value(payload.get("checked_at"), ""),
                "last_notified_at": _optional_string_value(payload.get("last_notified_at")),
                "last_failure_at": _optional_string_value(payload.get("last_failure_at")),
            }
    except Exception as exc:
        logger.debug("Failed to read update cache: %s", exc)
    return None


def _save_cached_state(payload: _CachedUpdateState) -> None:
    path = _cache_path()
    temp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except Exception as exc:
        logger.debug("Failed to write update cache: %s", exc)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def update_check_disabled() -> bool:
    return os.environ.get(UPDATE_CHECK_DISABLE_ENV, "").strip().lower() in _TRUE_VALUES


def _in_failure_backoff(cached: _CachedUpdateState | None) -> bool:
    failed_at = _iso_to_ts(cached.get("last_failure_at")) if cached else None
    return failed_at is not None and (_utc_now() - failed_at) < FAILURE_BACKOFF_SECONDS


def _build_info_from_cache(cached: _CachedUpdateState, *, current: str, used_cache: bool) -> dict[str, Any]:
    checked_at = cached.get("checked_at") or None
    return _build_update_info(
        current=current,
        latest=cached.get("latest_version") or current,
        source=cached.get("source"),
        url=cached.get("url"),
        status=cached.get("status") or "unknown",
        checked_at=checked_at,
        used_cache=used_cache,
        last_notified_at=cached.get("last_notified_at"),
    )


def _is_cache_fresh(cached: _CachedUpdateState) -> bool:
    checked_at_ts = _iso_to_ts(cached.get("checked_at"))
    if checked_at_ts is None:
        return False
    return (_utc_now() - checked_at_ts) < CACHE_TTL_SECONDS


def _fetch_update_status(current: str) -> _CachedUpdateState | None:
    checked_at = _ts_to_iso(_utc_now())
    pypi_latest = get_latest_version_pypi()
    if _is_newer(pypi_latest, current):
        assert pypi_latest is not None
        payload: _CachedUpdateState = {
            "status": "warn",
            "latest_version": pypi_latest,
            "source": "PyPI",
            "url": PYPI_RELEASE_URL,
            "checked_at": checked_at,
            "last_notified_at": None,
            "last_failure_at": None,
        }
        return payload

    github_latest = get_latest_version_github()
    if _is_newer(github_latest, current):
        assert github_latest is not None
        payload: _CachedUpdateState = {
            "status": "warn",
            "latest_version": github_latest,
            "source": "GitHub",
            "url": GITHUB_RELEASE_URL,
            "checked_at": checked_at,
            "last_notified_at": None,
            "last_failure_at": None,
        }
        return payload

    if pypi_latest or github_latest:
        latest = pypi_latest or github_latest or current
        payload = {
            "status": "ok",
            "latest_version": latest,
            "source": None,
            "url": None,
            "checked_at": checked_at,
            "last_notified_at": None,
            "last_failure_at": None,
        }
        return payload

    return None


def _unknown_info(current: str) -> dict[str, Any]:
    return _build_update_info(
        current=current,
        latest=current,
        source=None,
        url=None,
        status="unknown",
        checked_at=None,
        used_cache=False,
        last_notified_at=None,
    )


def check_for_updates(*, force_refresh: bool = False, persist: bool = True) -> dict[str, Any]:
    """
    Check if a newer version of gms-mcp is available.

    Results are cached for 24 hours under ~/.gms-mcp/doctor/update_status.json; a failed
    check is retried after an hour. ``persist=False`` keeps results in memory only.
    Set GMS_MCP_DISABLE_UPDATE_CHECK=1 to never contact PyPI or GitHub.
    """
    current = get_current_version()
    path = _cache_path()
    cached = _MEMORY_STATE.get(path) if not persist else None
    cached = cached or _load_cached_state()

    if update_check_disabled():
        return _build_info_from_cache(cached, current=current, used_cache=True) if cached else _unknown_info(current)

    if cached and not force_refresh and (_is_cache_fresh(cached) or _in_failure_backoff(cached)):
        if cached.get("checked_at") or cached.get("status") != "unknown":
            return _build_info_from_cache(cached, current=current, used_cache=True)
        return _unknown_info(current)

    fetched = _fetch_update_status(current)
    if fetched is not None:
        payload: _CachedUpdateState = {
            "status": fetched["status"],
            "latest_version": fetched["latest_version"],
            "source": fetched["source"],
            "url": fetched["url"],
            "checked_at": fetched["checked_at"],
            "last_notified_at": cached.get("last_notified_at") if cached else None,
            "last_failure_at": None,
        }
        _store_state(path, payload, persist=persist)
        return _build_info_from_cache(payload, current=current, used_cache=False)

    failed: _CachedUpdateState = (
        {**cached}
        if cached
        else {
            "status": "unknown",
            "latest_version": current,
            "source": None,
            "url": None,
            "checked_at": "",
            "last_notified_at": None,
            "last_failure_at": None,
        }
    )
    failed["last_failure_at"] = _ts_to_iso(_utc_now())
    _store_state(path, failed, persist=persist)
    if cached:
        return _build_info_from_cache(cached, current=current, used_cache=True)
    return _unknown_info(current)


def _store_state(path: Path, payload: _CachedUpdateState, *, persist: bool) -> None:
    if persist:
        _MEMORY_STATE.pop(path, None)
        _save_cached_state(payload)
    else:
        _MEMORY_STATE[path] = payload


def mark_update_notified(info: dict[str, Any]) -> None:
    """Persist the notification timestamp after a reminder is emitted."""
    timestamp = _ts_to_iso(_utc_now())
    cached = _load_cached_state() or {
        "status": "unknown",
        "latest_version": _string_value(info.get("current_version"), "0.0.0"),
        "source": None,
        "url": None,
        "checked_at": "",
        "last_notified_at": None,
        "last_failure_at": None,
    }
    cached["status"] = _string_value(info.get("status"), cached["status"])
    cached["latest_version"] = _string_value(
        info.get("latest_version"),
        _string_value(info.get("current_version"), cached["latest_version"]),
    )
    cached["source"] = _optional_string_value(info.get("source"))
    cached["url"] = _optional_string_value(info.get("url"))
    cached["checked_at"] = _string_value(info.get("checked_at"), cached["checked_at"])
    cached["last_notified_at"] = timestamp
    _save_cached_state(cached)


def read_cached_update_info() -> dict[str, Any] | None:
    """Read update status from the local cache only (never performs network I/O)."""
    if update_check_disabled():
        return None
    cached = _load_cached_state()
    if not cached or (not cached.get("checked_at") and cached.get("status") == "unknown"):
        return None
    return _build_info_from_cache(cached, current=get_current_version(), used_cache=True)


def refresh_update_cache_async() -> bool:
    """Refresh the 24h update cache in a background daemon thread when stale or missing."""
    global _REFRESH_IN_PROGRESS
    if update_check_disabled() or read_only_mode_enabled():
        return False
    cached = _load_cached_state()
    if cached and (_is_cache_fresh(cached) or _in_failure_backoff(cached)):
        return False
    with _REFRESH_LOCK:
        if _REFRESH_IN_PROGRESS:
            return False
        _REFRESH_IN_PROGRESS = True

    def _run() -> None:
        global _REFRESH_IN_PROGRESS
        try:
            check_for_updates(force_refresh=False, persist=True)
        except Exception as exc:
            logger.debug("Background update refresh failed: %s", exc)
        finally:
            with _REFRESH_LOCK:
                _REFRESH_IN_PROGRESS = False

    threading.Thread(target=_run, name="gms-mcp-update-refresh", daemon=True).start()
    return True


def get_cli_update_notice() -> str | None:
    """Return a once-daily CLI update line from cache and trigger async refresh if stale."""
    if update_check_disabled() or read_only_mode_enabled():
        return None
    refresh_update_cache_async()
    info = read_cached_update_info()
    if not info or not info.get("update_available") or not info.get("notification_due"):
        return None
    mark_update_notified(info)
    return (
        f"[gms-mcp] Update available: {info['current_version']} -> {info['latest_version']}. "
        f"Run `gms upgrade` (or `{info['upgrade_command']}`)."
    )


def get_mcp_update_hint() -> dict[str, Any] | None:
    """Return a compact cached update hint for MCP tool results and refresh asynchronously if stale."""
    if update_check_disabled():
        return None
    refresh_update_cache_async()
    info = read_cached_update_info()
    if not info or not info.get("update_available"):
        return None
    return {
        "current_version": info["current_version"],
        "latest_version": info["latest_version"],
        "upgrade_command": info["upgrade_command"],
        "hint": (
            f"gms-mcp {info['current_version']} -> {info['latest_version']} is available. "
            f"Let the user know they can upgrade with `gms upgrade` (or `{info['upgrade_command']}`)."
        ),
    }
