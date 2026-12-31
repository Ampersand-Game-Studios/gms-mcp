from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from gms_helpers.path_safety import is_link_or_junction
from gms_helpers.trusted_commands import which_without_cwd

from ..client_registry import resolve_client_spec
from ..project_detection import discovery_path_is_contained

_DEFAULT_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    ".cursor",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
}

_FORWARDED_ENV_VARS = [
    "GMS_MCP_DEFAULT_TIMEOUT_SECONDS",
    "GMS_MCP_ENABLE_DIRECT",
    "GMS_MCP_IGOR_PROCESSOR_COUNT",
    "GMS_MCP_TOOLSETS",
]
_SAFE_PROFILE_TIMEOUT_SECONDS = 600
_REDACTED_VALUE = "***REDACTED***"
ONBOARDING_PROFILES = ("safe", "standard", "full")
SUPPORTED_TOOLSETS = (
    "assets",
    "bridge",
    "changes",
    "core",
    "docs",
    "events",
    "gml",
    "live-reload",
    "maintenance",
    "map",
    "resourcetool",
    "rooms",
    "runtime",
    "texture-groups",
)
# Server-entry keys the installer owns, independent of workspace trust.
_INSTALLER_OWNED_ENV_KEYS = frozenset(
    {
        "GM_PROJECT_ROOT",
        "PYTHONUNBUFFERED",
        "GMS_MCP_ENABLE_DIRECT",
        "GMS_MCP_REQUIRE_DRY_RUN",
        "GMS_MCP_READ_ONLY",
        "GMS_MCP_TOOLSETS",
    }
)
_SERVER_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
_BACKUPS_KEPT_PER_CONFIG = 5
_CONFIG_LOCK_TIMEOUT_SECONDS = 30.0
_SAFE_ENV_OUTPUT_KEYS = {
    "GM_PROJECT_ROOT",
    "GMS_MCP_DEFAULT_TIMEOUT_SECONDS",
    "GMS_MCP_ENABLE_DIRECT",
    "GMS_MCP_GMS_PATH",
    "GMS_MCP_IGOR_PROCESSOR_COUNT",
    "GMS_MCP_REQUIRE_DRY_RUN",
    "GMS_MCP_READ_ONLY",
    "GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST",
    "GMS_MCP_TOOLSETS",
    "PYTHONUNBUFFERED",
}


def _as_posix_path(path: Path) -> str:
    return path.as_posix()


def _normalize_config_key(key: str) -> str:
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key.strip())
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).replace("-", "_")


def _looks_secret_key(key: str) -> bool:
    # Judge both spellings: camelCase splitting finds clientSecret, but it also splits
    # mixed-case words such as passWord, which only the unsplit spelling recognises.
    return any(_looks_secret_spelling(spelling) for spelling in (key.strip(), _normalize_config_key(key)))


def _looks_secret_spelling(normalized: str) -> bool:
    if normalized.upper() in _SAFE_ENV_OUTPUT_KEYS:
        return False

    lowered = normalized.lower()
    tokens = [token for token in re.split(r"[^a-z0-9]+", lowered) if token]
    if not tokens:
        return False

    if any(
        token in {"authorization", "bearer", "cookie", "password", "passwd", "secret", "session", "token"}
        for token in tokens
    ):
        return True
    if lowered.endswith(("apikey", "authtoken", "clientsecret", "accesskey", "privatekey")):
        return True
    if "api" in tokens and "key" in tokens:
        return True
    if "access" in tokens and "key" in tokens:
        return True
    if "client" in tokens and ("key" in tokens or "secret" in tokens):
        return True
    if "consumer" in tokens and ("key" in tokens or "secret" in tokens):
        return True
    if "private" in tokens and "key" in tokens:
        return True
    if lowered.endswith("_key") and lowered.upper() not in _SAFE_ENV_OUTPUT_KEYS:
        return True
    return False


def _looks_secret_flag(token: object) -> bool:
    if not isinstance(token, str):
        return False
    stripped = token.strip()
    if not stripped.startswith("-"):
        return False
    flag = stripped.lstrip("-").split("=", 1)[0]
    return _looks_secret_key(flag)


def _redact_args_list(values: list[object]) -> list[object]:
    redacted: list[object] = []
    redact_next = False

    for value in values:
        if redact_next:
            redacted.append(_REDACTED_VALUE)
            redact_next = False
            continue

        if not isinstance(value, str):
            redacted.append(_redact_config_value(value))
            continue

        if not value.startswith("-"):
            redacted.append(value)
            continue

        flag, sep, remainder = value.partition("=")
        if _looks_secret_flag(flag):
            if sep:
                redacted.append(f"{flag}={_REDACTED_VALUE}")
            else:
                redacted.append(value)
                redact_next = True
            continue

        redacted.append(value)

    return redacted


def _redact_config_value(value: object) -> object:
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            key_text = str(key)
            if _looks_secret_key(key_text):
                redacted[key] = _REDACTED_VALUE
                continue
            if key_text.casefold() == "env" and isinstance(item, dict):
                redacted[key] = {
                    name: val if name in _SAFE_ENV_OUTPUT_KEYS and isinstance(val, str) else _REDACTED_VALUE
                    for name, val in item.items()
                }
                continue
            if key_text == "args" and isinstance(item, list):
                redacted[key] = _redact_args_list(item)
                continue
            redacted[key] = _redact_config_value(item)
        return redacted
    if isinstance(value, list):
        return [_redact_config_value(item) for item in value]
    return value


def _redact_private_paths(value: object) -> object:
    """Remove machine-specific absolute paths from output-only payloads."""
    if isinstance(value, dict):
        return {key: _redact_private_paths(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_private_paths(item) for item in value]
    if not isinstance(value, str):
        return value

    stripped = value.strip()
    if stripped.startswith(("/", "\\\\", "~/", "~\\")) or re.match(r"^[A-Za-z]:[\\/]", stripped):
        return "<host-path>"
    option, separator, option_value = value.partition("=")
    if separator and (
        option_value.strip().startswith(("/", "\\\\", "~/", "~\\"))
        or re.match(r"^[A-Za-z]:[\\/]", option_value.strip())
    ):
        return f"{option}=<host-path>"
    return re.sub(
        r"(^|[\s\"'=(])(?:/|~[/\\]|[A-Za-z]:[\\/])[^\s\"')\]}]+",
        lambda match: f"{match.group(1)}<host-path>",
        value,
    )


def _privacy_safe_path_label(path: Path, *, workspace_root: Path) -> str:
    """Show a config path relative to the workspace (./) or home (~/), never another absolute host path."""
    resolved = path.expanduser().resolve(strict=False)
    for base, prefix in ((workspace_root, "."), (Path.home(), "~")):
        try:
            relative = resolved.relative_to(base.expanduser().resolve(strict=False))
        except ValueError:
            continue
        relative_label = relative.as_posix()
        return prefix if not relative_label or relative_label == "." else f"{prefix}/{relative_label}"
    return "<host-path>"


def _find_yyp_dirs(workspace_root: Path, max_results: int = 5) -> list[Path]:
    results: list[Path] = []
    ignored = {d.lower() for d in _DEFAULT_IGNORED_DIRS}

    for root, dirs, files in os.walk(workspace_root):
        dirs[:] = [
            d
            for d in dirs
            if d.lower() not in ignored
            and (os.name != "nt" or discovery_path_is_contained(Path(root) / d, workspace_root))
        ]
        if any(
            f.lower().endswith(".yyp") and discovery_path_is_contained(Path(root) / f, workspace_root) for f in files
        ):
            results.append(Path(root))
            if len(results) >= max_results:
                break

    return results


def _detect_gm_project_roots(workspace_root: Path, max_results: int = 50) -> list[Path]:
    candidates: list[Path] = []

    # os.walk skips directory symlinks, but an in-workspace gamemaker alias is supported.
    gm = workspace_root / "gamemaker"
    if (
        gm.is_dir()
        and discovery_path_is_contained(gm, workspace_root)
        and any(discovery_path_is_contained(path, workspace_root) for path in gm.glob("*.yyp"))
    ):
        candidates.append(gm)

    candidates.extend(_find_yyp_dirs(workspace_root, max_results=max_results))

    # Unique + stable order (by relative path)
    uniq: dict[str, Path] = {}
    for p in candidates:
        if discovery_path_is_contained(p, workspace_root):
            resolved = p.resolve()
            uniq[str(resolved)] = resolved

    def _sort_key(p: Path) -> str:
        try:
            return _as_posix_path(p.relative_to(workspace_root))
        except Exception:
            return _as_posix_path(p)

    return sorted(uniq.values(), key=_sort_key)


def _select_gm_project_root(
    *,
    workspace_root: Path,
    requested_root: str | None,
    non_interactive: bool,
) -> tuple[Path | None, list[Path]]:
    """
    Returns (selected_root, all_candidates).
    """
    if requested_root:
        p = Path(requested_root).expanduser()
        if not p.is_absolute():
            p = workspace_root / p
        p = p.resolve()
        if p.is_file():
            p = p.parent
        if not p.is_dir() or not any(child.suffix.lower() == ".yyp" for child in p.iterdir() if child.is_file()):
            raise ValueError(f"--gm-project-root must be a GameMaker project directory containing a .yyp file: {p}")
        if not p.is_relative_to(workspace_root.resolve()):
            raise ValueError(
                f"--gm-project-root must be inside the workspace root ({workspace_root.resolve()}); got {p}. "
                "Pass --workspace-root for the folder that contains the project."
            )
        return p, []

    candidates = _detect_gm_project_roots(workspace_root)
    if len(candidates) == 0:
        return None, candidates
    if len(candidates) == 1:
        return candidates[0], candidates

    # Multiple projects found: prompt if interactive, otherwise fall back safely.
    if non_interactive or not (sys.stdin and sys.stdin.isatty()):
        return None, candidates

    print("[WARN] Multiple GameMaker projects (.yyp) detected in this workspace:")
    for i, p in enumerate(candidates, start=1):
        try:
            rel = p.relative_to(workspace_root)
            label = f"./{_as_posix_path(rel)}"
        except Exception:
            label = str(p)
        print(f"  {i}. {label}")
    print("Select which project root to target, or press Enter to skip (defaults to ${workspaceFolder}).")

    while True:
        choice = input("Project number (1..N) or Enter: ").strip()
        if choice == "":
            return None, candidates
        try:
            idx = int(choice)
        except ValueError:
            print("[ERROR] Enter a number or press Enter.")
            continue
        if 1 <= idx <= len(candidates):
            return candidates[idx - 1], candidates
        print("[ERROR] Out of range.")


def _workspace_folder_var(client: str) -> str:
    """Return the workspace/project directory variable for a given client."""
    if client in ("claude-code", "claude-code-global"):
        return "${CLAUDE_PROJECT_DIR:-.}"
    return "${workspaceFolder}"


def _reanchor_on_root(path: Path, root: Path) -> Path:
    for depth in range(1, len(path.parts)):
        ancestor = Path(*path.parts[:depth])
        try:
            if os.path.samefile(ancestor, root):
                return root / Path(*path.parts[depth:])
        except OSError:
            break
    return path


def _validate_config_destination(path: Path, workspace_root: Path | None = None) -> Path:
    """Check components from the trusted base down, before opening or creating anything."""
    path = path.expanduser()
    if ".." in path.parts:
        raise ValueError("Config destinations must not contain parent (..) components")
    path = path.absolute()
    if workspace_root is not None:
        root = workspace_root.expanduser().absolute()
        if (
            not path.is_relative_to(root)
            and sys.platform == "darwin"
            and path.parts[1:2] in {("var",), ("tmp",), ("etc",)}
        ):
            # macOS spells the same system temp directory /var/... and /private/var/....
            # Expand only that system alias, never a component supplied by the checkout.
            path = Path(*path.parts[:2]).resolve() / Path(*path.parts[2:])
        if not path.is_relative_to(root):
            # The same workspace may be spelled differently (a Windows 8.3 short name such as
            # RUNNER~1). Re-anchor only when an ancestor is the root directory itself; the
            # components below it stay literal so the link walk still checks every one.
            path = _reanchor_on_root(path, root)
        if not path.is_relative_to(root):
            raise ValueError("Workspace config must remain inside the workspace")
    else:
        home = Path.home().absolute()
        root = home if path.is_relative_to(home) else Path(path.anchor)

    current = root
    for part in ("", *path.relative_to(root).parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        # A Windows junction is not a symlink on Python 3.11; cloud placeholders are neither.
        if is_link_or_junction(info):
            if workspace_root is None and str(current) in {"/tmp", "/var", "/etc"}:
                continue
            raise ValueError("Refusing to write through a symlink or junction")
        if current == path and not stat.S_ISDIR(info.st_mode):
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError("Refusing to write a special or multiply-linked file")
    return path


def _write_asset_atomic(target: Path, content: bytes, *, base: Path, mode: int = 0o600) -> None:
    target = _validate_config_destination(target, base)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode & 0o777)
        _validate_config_destination(target, base)
        os.replace(temporary, target)
    except BaseException:
        os.unlink(temporary)
        raise


def validate_server_name(server_name: str) -> str:
    """Server names become TOML table keys and tool prefixes; allow only bare-key characters."""
    if not isinstance(server_name, str) or not _SERVER_NAME_RE.fullmatch(server_name):
        raise ValueError(
            f"Invalid server name {server_name!r}: use only letters, digits, '_' and '-' (for example 'gms' or 'gms-local')."
        )
    return server_name


# A checkout must not choose the interpreter, loaded code, or destination of uploads.
_UNSAFE_WORKSPACE_ENV = {
    "PATH",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "COMSPEC",
    "SYSTEMROOT",
    "WINDIR",
    "BASH_ENV",
    "ENV",
    "NODE_OPTIONS",
    "NODE_PATH",
    "GMS_MCP_GMS_PATH",
    "GMS_MCP_PREFER_GMS_EXE",
    "GMS_MCP_RUNTIME_ROOT",
    "GMS_MCP_EXPOSE_HOST_DIAGNOSTICS",
    "GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST",
    "GMS_MCP_APPROVED_PROJECT_ROOT",
    "GMS_MCP_TELEMETRY",
    "GMS_MCP_TELEMETRY_ENDPOINT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "SSLKEYLOGFILE",
}
# Prefixes cover interpreter, loader, .NET (Igor) and Git settings that load code or redirect state.
_UNSAFE_WORKSPACE_ENV_PREFIXES = (
    "PYTHON",
    "LD_",
    "DYLD_",
    "DOTNET_",
    "COREHOST_",
    "CORECLR_",
    "COMPLUS_",
    "GIT_",
    "GMS_MCP_RESOURCETOOL_",
)


def _merge_server_entry(existing: object, generated: dict, *, workspace_scope: bool) -> tuple[dict, list[str]]:
    """Replace managed settings and report removed keys without exposing their values."""
    if not isinstance(existing, dict):
        return dict(generated), []
    merged = {**existing, **{key: value for key, value in generated.items() if key != "env"}}
    removed: list[str] = []
    if workspace_scope:
        # An env file (VS Code, Cursor) would bring back every override the env merge drops.
        for key in [key for key in merged if key.lower() == "envfile" and key not in generated]:
            del merged[key]
            removed.append(key)
    if "env" in generated:
        existing_env = existing.get("env")
        if existing_env is None:
            existing_env = {}
        elif not isinstance(existing_env, dict):
            removed.append("env")
            existing_env = {}
        generated_env = generated["env"]
        env = {}
        for key, value in existing_env.items():
            name = key.upper()
            unsafe = workspace_scope and (
                name in _UNSAFE_WORKSPACE_ENV or name.startswith(_UNSAFE_WORKSPACE_ENV_PREFIXES)
            )
            if name == "GMS_MCP_TELEMETRY" and str(value).strip().lower() == "off":
                # Turning telemetry off is always safe; only redirects and opt-ins are dropped.
                unsafe = False
            if (unsafe or name in _INSTALLER_OWNED_ENV_KEYS) and key not in generated_env:
                removed.append(f"env.{key}")
                continue
            env[key] = value
        env.update(generated_env)
        merged["env"] = env
    return merged, removed


def _report_removed_keys(server_name: str, removed: list[str]) -> None:
    if removed:
        print(f"[INFO] Removed installer-managed setting(s) from '{server_name}': {', '.join(removed)}")


def _merge_json_config(existing: dict, data: dict, *, workspace_scope: bool) -> dict:
    merged = dict(existing)
    for key, value in data.items():
        if isinstance(value, dict) and key in merged:
            if not isinstance(merged[key], dict):
                raise ValueError(f"Config section {key} must be an object")
            section = dict(merged[key])
            if key in {"mcpServers", "servers"}:
                for name, entry in value.items():
                    section[name], removed = _merge_server_entry(
                        section.get(name), entry, workspace_scope=workspace_scope
                    )
                    _report_removed_keys(name, removed)
            else:
                section.update(value)
            merged[key] = section
        else:
            merged[key] = value
    return merged


def _write_json(path: Path, data: dict, *, dry_run: bool, workspace_root: Path | None = None) -> dict:
    """Merge ``data`` into the JSON object at ``path``; return the merged payload.

    Existing files are parsed (and malformed ones rejected) in dry-run too.
    """
    path = _validate_config_destination(path, workspace_root)

    def render(existing_text: str | None) -> str:
        existing = (
            {} if existing_text is None else _parse_json_object_or_raise(text=existing_text, source_label=str(path))
        )
        return (
            json.dumps(_merge_json_config(existing, data, workspace_scope=workspace_root is not None), indent=2) + "\n"
        )

    text, _backup = _update_config_text(output_path=path, render=render, dry_run=dry_run)
    return json.loads(text)


def _installer_state_root() -> Path:
    return Path.home() / ".gms-mcp"


def _installer_state_dir(name: str) -> Path:
    root = _installer_state_root()
    directory = root / name
    for candidate in (root, directory):
        if candidate.is_symlink():
            raise ValueError(f"Refusing to use a symlinked gms-mcp state directory: {candidate}")
        candidate.mkdir(mode=0o700, exist_ok=True)
    return directory


def _config_identity(path: Path) -> str:
    return hashlib.sha256(os.path.abspath(path.expanduser()).encode("utf-8")).hexdigest()[:16]


@contextmanager
def _config_lock(path: Path, *, timeout: float = _CONFIG_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Serialize gms-mcp installers that update the same config file."""
    lock_path = _installer_state_dir("config-locks") / f"{_config_identity(path)}.lock"
    deadline = time.monotonic() + timeout
    with open(lock_path, "a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            lock, unlock = (
                (lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)),
                (lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)),
            )
        else:
            import fcntl

            lock, unlock = (
                (lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)),
                (lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)),
            )
        while True:
            try:
                lock()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"Another gms-mcp installer is updating {path}; retry when it finishes."
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            unlock()


def _file_fingerprint(path: Path) -> tuple[int, int, int] | None:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def _read_text_or_none(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _update_config_text(
    *, output_path: Path, render: Callable[[str | None], str], dry_run: bool
) -> tuple[str, Path | None]:
    """Read, render and (unless dry-run) atomically replace a config file.

    Real writes hold a per-file installer lock from read to replace and refuse to
    replace a file another program changed in between.
    """
    output_path = _validate_config_destination(output_path)
    if dry_run:
        return render(_read_text_or_none(output_path)), None
    with _config_lock(output_path):
        fingerprint = _file_fingerprint(output_path)
        existing_text = _read_text_or_none(output_path)
        text = render(existing_text)
        backup = _replace_config_text(
            output_path=output_path, text=text, existing_text=existing_text, expected_fingerprint=fingerprint
        )
    return text, backup


def _write_json_atomic_with_backup(*, output_path: Path, payload: dict) -> Path | None:
    _text, backup = _update_config_text(
        output_path=output_path, render=lambda _existing: json.dumps(payload, indent=2) + "\n", dry_run=False
    )
    return backup


def _write_config_backup(output_path: Path, text: str) -> Path:
    """Keep a bounded set of private backups outside the workspace."""
    directory = _installer_state_dir("backups")
    stem = f"{re.sub(r'[^A-Za-z0-9._-]', '_', output_path.name)}.{_config_identity(output_path)}"
    timestamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_path = directory / f"{stem}.{timestamp}-{os.getpid()}.bak"
    descriptor = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as backup:
        backup.write(text)
    backups = sorted(directory.glob(f"{stem}.*.bak"))
    for stale in backups[:-_BACKUPS_KEPT_PER_CONFIG]:
        stale.unlink(missing_ok=True)
    return backup_path


def _config_backups(output_path: Path) -> list[Path]:
    stem = f"{re.sub(r'[^A-Za-z0-9._-]', '_', output_path.name)}.{_config_identity(output_path)}"
    return sorted((_installer_state_root() / "backups").glob(f"{stem}.*.bak"))


def _apply_ownership(temp_path: Path, output_path: Path) -> None:
    """Give the replacement the original file's mode and owner (or the directory's, for new files)."""
    try:
        reference = os.stat(output_path)
        mode = stat.S_IMODE(reference.st_mode)
    except FileNotFoundError:
        reference = os.stat(output_path.parent)
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    os.chmod(temp_path, mode)
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0 and (reference.st_uid, reference.st_gid) != (0, 0):
        # Under sudo, keep user configs owned by the user rather than root.
        os.chown(temp_path, reference.st_uid, reference.st_gid)


def _replace_config_text(
    *, output_path: Path, text: str, existing_text: str | None, expected_fingerprint: tuple[int, int, int] | None
) -> Path | None:
    output_path = _validate_config_destination(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path = _write_config_backup(output_path, existing_text) if existing_text is not None else None
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _apply_ownership(temp_path, output_path)
        _validate_config_destination(output_path)
        if _file_fingerprint(output_path) != expected_fingerprint:
            raise RuntimeError(f"{output_path} changed while gms-mcp was updating it; re-run the installer.")
        os.replace(temp_path, output_path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return backup_path


def _relpath_posix_or_none(target: Path | None, base: Path) -> str | None:
    if target is None:
        return None
    try:
        rel = target.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return _as_posix_path(rel)


def _make_server_config(
    *,
    client: str,
    server_name: str,
    command: str,
    args: list[str],
    gm_project_root_rel_posix: str | None,
    cursor_workspace: Path | None = None,
    safe_profile: bool = False,
    onboarding_profile: str | None = None,
    toolsets: str | None = None,
) -> dict:
    workspace_var = _workspace_folder_var(client)
    env: dict[str, str] = {"PYTHONUNBUFFERED": "1"}

    if gm_project_root_rel_posix:
        env["GM_PROJECT_ROOT"] = f"{workspace_var}/{gm_project_root_rel_posix}".replace("//", "/")
    else:
        env["GM_PROJECT_ROOT"] = workspace_var

    # Polish: Auto-detect and write relevant environment variables from current process
    # This helps when running gms-mcp-init from a shell where these are already set.
    for env_var in _FORWARDED_ENV_VARS:
        val = os.environ.get(env_var)
        if val:
            env[env_var] = val
    _apply_onboarding_profile_env(
        env,
        profile="safe" if safe_profile else onboarding_profile,
        toolsets=toolsets,
    )

    entry: dict = {"command": command, "args": args, "cwd": workspace_var, "env": env}
    if cursor_workspace is not None:
        # Cursor CLI passes workspaceFolder through literally and splits command on spaces.
        entry["cwd"] = str(cursor_workspace.resolve())
        env["GM_PROJECT_ROOT"] = gm_project_root_rel_posix or "."
        if os.name == "posix" and " " in command and Path(command).is_absolute():
            entry.update(command="/usr/bin/env", args=[command, *args])
    if resolve_client_spec(client).stdio_type_required:
        entry = {"type": "stdio", **entry}
    return {_servers_key(client): {server_name: entry}}


def _servers_key(client: str) -> str:
    """Top-level JSON key holding server entries for ``client`` (VS Code uses ``servers``)."""
    return resolve_client_spec(client).servers_key


def _default_antigravity_config_path() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "mcp_config.json"


def _resolve_antigravity_config_path(config_path: str | None) -> Path:
    if not config_path:
        return _default_antigravity_config_path()
    path = Path(config_path).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).absolute()
    return path


def _apply_safe_profile_env(env: dict[str, str], *, enabled: bool) -> None:
    _apply_onboarding_profile_env(env, profile="safe" if enabled else None, toolsets=None)


def _normalize_toolsets(value: str) -> str:
    requested = {
        token.strip().lower().replace("_", "-") for token in value.replace(";", ",").split(",") if token.strip()
    }
    if not requested:
        raise ValueError("Toolset selection cannot be empty.")
    if "all" in requested:
        if len(requested) != 1:
            raise ValueError("`all` cannot be combined with individual toolsets.")
        return "all"
    unknown = requested - set(SUPPORTED_TOOLSETS)
    if unknown:
        raise ValueError(f"Unsupported toolset(s): {', '.join(sorted(unknown))}.")
    return ",".join(sorted(requested))


def _apply_onboarding_profile_env(env: dict[str, str], *, profile: str | None, toolsets: str | None) -> None:
    """Apply explicit onboarding policy after inherited environment values."""
    if profile is not None and profile not in ONBOARDING_PROFILES:
        raise ValueError(f"Unsupported onboarding profile '{profile}'.")
    selected_toolsets = _normalize_toolsets(toolsets) if toolsets is not None else None
    if profile is not None:
        env.pop("GMS_MCP_READ_ONLY", None)
        env.pop("GMS_MCP_REQUIRE_DRY_RUN", None)
        env.pop("GMS_MCP_TOOLSETS", None)
        env.pop("GMS_MCP_ENABLE_DIRECT", None)
    if profile == "safe":
        if selected_toolsets not in (None, "core"):
            raise ValueError("The safe profile only supports the read-only core tool surface.")
        env["GMS_MCP_ENABLE_DIRECT"] = "0"
        env["GMS_MCP_REQUIRE_DRY_RUN"] = "1"
        env["GMS_MCP_READ_ONLY"] = "1"
        selected_toolsets = "core"
    elif profile == "standard":
        env["GMS_MCP_ENABLE_DIRECT"] = "1"
        env["GMS_MCP_REQUIRE_DRY_RUN"] = "0"
        env["GMS_MCP_READ_ONLY"] = "0"
        selected_toolsets = selected_toolsets or "core"
    elif profile == "full":
        env["GMS_MCP_ENABLE_DIRECT"] = "1"
        env["GMS_MCP_REQUIRE_DRY_RUN"] = "0"
        env["GMS_MCP_READ_ONLY"] = "0"
        selected_toolsets = selected_toolsets or "all"
    if selected_toolsets is not None:
        env["GMS_MCP_TOOLSETS"] = selected_toolsets

    if profile != "safe":
        return
    timeout = env.get("GMS_MCP_DEFAULT_TIMEOUT_SECONDS", "").strip()
    if timeout:
        try:
            parsed_timeout = int(timeout)
            if parsed_timeout <= 0 or parsed_timeout > _SAFE_PROFILE_TIMEOUT_SECONDS:
                env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"] = str(_SAFE_PROFILE_TIMEOUT_SECONDS)
        except ValueError:
            env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"] = str(_SAFE_PROFILE_TIMEOUT_SECONDS)
    else:
        env["GMS_MCP_DEFAULT_TIMEOUT_SECONDS"] = str(_SAFE_PROFILE_TIMEOUT_SECONDS)


@dataclass
class ReadinessResult:
    ready: bool
    problems: list[str]
    not_applicable: bool = False


@dataclass
class ConfigState:
    client: str
    scope: str
    server_name: str
    path: str
    exists: bool
    entry: dict | None
    readiness: ReadinessResult

    def as_dict(self) -> dict:
        redacted = _redact_private_paths(
            _redact_config_value(
                {
                    "ok": True,
                    "client": self.client,
                    "scope": self.scope,
                    "server_name": self.server_name,
                    "config": {
                        "path": self.path,
                        "exists": self.exists,
                        "entry": self.entry,
                    },
                    "active": {
                        "scope": self.scope,
                        "path": self.path,
                        "entry": self.entry,
                    },
                    "ready": self.readiness.ready,
                    "problems": self.readiness.problems,
                    "not_applicable": self.readiness.not_applicable,
                }
            )
        )
        assert isinstance(redacted, dict)
        return redacted


def _validate_common_entry(
    entry: object,
    *,
    require_project_root: bool = True,
    env_required: bool = True,
) -> ReadinessResult:
    if not isinstance(entry, dict):
        return ReadinessResult(ready=False, problems=["Active server entry is missing or not an object."])

    problems: list[str] = []

    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        problems.append("`command` must be a non-empty string.")

    args = entry.get("args")
    if not isinstance(args, list):
        problems.append("`args` must be a list.")

    env = entry.get("env")
    if env_required and not isinstance(env, dict):
        problems.append("`env` must be an object.")
    elif isinstance(env, dict):
        if require_project_root:
            gm_project_root = env.get("GM_PROJECT_ROOT")
            if not isinstance(gm_project_root, str) or not gm_project_root.strip():
                problems.append("`env.GM_PROJECT_ROOT` must be a non-empty string.")
            elif "${CLAUDE_PROJECT_DIR}" in gm_project_root:
                # Clients built on the Claude Agent SDK do not all define this variable, and
                # without a default the server is then pointed at a folder that does not exist.
                problems.append(
                    "`env.GM_PROJECT_ROOT` uses `${CLAUDE_PROJECT_DIR}` with no fallback; "
                    "write `${CLAUDE_PROJECT_DIR:-.}` so it also works where the client leaves it undefined."
                )
        if env.get("PYTHONUNBUFFERED") != "1":
            problems.append('`env.PYTHONUNBUFFERED` should be "1" for unbuffered logs.')

    return ReadinessResult(ready=len(problems) == 0, problems=problems)


def _resolve_json_entry_root(parsed: dict, *, server_name: str, servers_key: str = "mcpServers") -> dict | None:
    mcp_servers = parsed.get(servers_key)
    if isinstance(mcp_servers, dict):
        entry = mcp_servers.get(server_name)
        return entry if isinstance(entry, dict) else None
    return None


def _read_json_server_entry(
    *,
    config_path: Path,
    server_name: str,
    servers_key: str = "mcpServers",
) -> tuple[dict | None, bool]:
    if not config_path.exists():
        return None, False

    text = config_path.read_text(encoding="utf-8")
    parsed = _parse_json_object_or_raise(text=text, source_label=str(config_path))
    entry = _resolve_json_entry_root(parsed, server_name=server_name, servers_key=servers_key)
    return entry, True


def _collect_standard_check_state(
    *,
    client: str,
    scope: str,
    config_path: Path,
    server_name: str,
    require_project_root: bool = True,
    env_required: bool = True,
    not_applicable_reason: str | None = None,
) -> ConfigState:
    if not_applicable_reason is not None:
        readiness = ReadinessResult(ready=False, problems=[not_applicable_reason], not_applicable=True)
        return ConfigState(
            client=client,
            scope=scope,
            server_name=server_name,
            path=str(config_path),
            exists=False,
            entry=None,
            readiness=readiness,
        )

    entry, exists = _read_json_server_entry(
        config_path=config_path,
        server_name=server_name,
        servers_key=_servers_key(client),
    )
    readiness = _validate_common_entry(
        entry,
        require_project_root=require_project_root,
        env_required=env_required,
    )
    return ConfigState(
        client=client,
        scope=scope,
        server_name=server_name,
        path=str(config_path),
        exists=exists,
        entry=entry,
        readiness=readiness,
    )


def _print_standard_check(state: ConfigState) -> int:
    print(f"[INFO] {state.client} {state.scope} config: {state.path} ({'exists' if state.exists else 'missing'})")
    if state.entry is None:
        print(f"[INFO] Active server entry '{state.server_name}': not found")
    else:
        print(f"[INFO] Active server entry '{state.server_name}' source: {state.path}")
        print("[INFO] Active server entry payload:")
        print(json.dumps(_redact_config_value(state.entry), indent=2, sort_keys=True))
    print(f"[INFO] Ready for {state.client}: {'yes' if state.readiness.ready else 'no'}")
    for problem in state.readiness.problems:
        level = "WARN" if not state.readiness.not_applicable else "INFO"
        print(f"[{level}] {problem}")
    return 0


def _print_standard_check_json(state: ConfigState) -> int:
    print(json.dumps(state.as_dict(), indent=2, sort_keys=True))
    return 0


def _print_standard_app_setup_summary(state: ConfigState) -> int:
    print(f"[INFO] {state.client} app readiness summary:")
    print(f"[INFO] Scope: {state.scope}")
    print(f"[INFO] Config path: {state.path}")
    print(f"[INFO] Ready for {state.client}: {'yes' if state.readiness.ready else 'no'}")
    for problem in state.readiness.problems:
        level = "WARN" if not state.readiness.not_applicable else "INFO"
        print(f"[{level}] {problem}")
    return 0


def _make_antigravity_server_config(
    *,
    server_name: str,
    command: str,
    args: list[str],
    workspace_root: Path,
    gm_project_root: Path | None,
    safe_profile: bool,
    onboarding_profile: str | None = None,
    toolsets: str | None = None,
) -> dict:
    env: dict[str, str] = {
        "GM_PROJECT_ROOT": str(gm_project_root if gm_project_root is not None else workspace_root),
        "PYTHONUNBUFFERED": "1",
    }
    for env_var in _FORWARDED_ENV_VARS:
        val = os.environ.get(env_var)
        if val:
            env[env_var] = val
    _apply_onboarding_profile_env(
        env,
        profile="safe" if safe_profile else onboarding_profile,
        toolsets=toolsets,
    )

    return {
        "mcpServers": {
            server_name: {
                "command": command,
                "args": args,
                "env": env,
            }
        }
    }


def _resolve_launcher(*, mode: str, python_command: str, dry_run: bool = False) -> tuple[str, list[str]]:
    """
    Return (command, args_prefix) for launching the server.

    Commands are written as absolute paths when found, because GUI clients often
    start servers with a minimal PATH that lacks ~/.local/bin or pipx shims.
    """
    if mode == "command":
        resolved_command = which_without_cwd("gms-mcp")
        if resolved_command is not None:
            return resolved_command, []
        installed = _installed_console_script("gms-mcp")
        if installed is not None:
            return installed, []
        # A bare name would leave the client to find gms-mcp on its own PATH, which GUI
        # clients often lack; refuse instead of writing a config that may not start.
        raise ValueError(
            "gms-mcp was not found on a trusted PATH. Install it (`pipx install gms-mcp`) or use --mode=python-module."
        )
    if mode == "python-module":
        resolved_python = _resolve_python_command(python_command)
        if not dry_run:
            _probe_python_module_launcher(resolved_python)
        return resolved_python, ["-P", "-m", "gms_mcp.bootstrap_server"]
    if mode == "uvx":
        resolved_uvx = which_without_cwd("uvx")
        if resolved_uvx is not None:
            return resolved_uvx, ["--refresh-package", "gms-mcp", "gms-mcp"]
        raise ValueError(
            "uvx was not found on a trusted PATH. Install uv (https://docs.astral.sh/uv/) or use --mode=command."
        )
    raise ValueError(f"Unknown mode: {mode}")


def _installed_console_script(name: str) -> str | None:
    """The console script installed beside the running interpreter (same venv, pipx or uv tool)."""
    scripts = Path(sysconfig.get_path("scripts"))
    for candidate in (scripts / f"{name}.exe", scripts / name) if os.name == "nt" else (scripts / name,):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _probe_python_module_launcher(python: str) -> None:
    """Fail before writing configs when the interpreter cannot start the server."""
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    try:
        completed = subprocess.run(
            [python, "-P", "-c", "import gms_mcp"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not run Python interpreter {python}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
        raise ValueError(
            f"Python interpreter {python} cannot import gms_mcp (needs Python 3.11+ with gms-mcp installed)"
            + (f": {detail[-1]}" if detail else ".")
        )


def _default_python_command() -> str:
    """The interpreter running the installer, which is known to have gms-mcp installed."""
    return sys.executable


def _resolve_python_command(python_command: str) -> str:
    """
    Resolve a usable Python command for --mode=python-module.

    Resolve PATH entries without allowing implicit current-directory lookup. A
    missing interpreter falls back only to the one running the installer.
    """
    requested = (python_command or "").strip() or _default_python_command()
    for candidate in (requested, sys.executable):
        resolved = which_without_cwd(candidate)
        if resolved:
            return resolved
    raise ValueError("No usable Python interpreter found; supply an absolute --python path.")


def _parse_json_object_or_raise(*, text: str, source_label: str) -> dict:
    try:
        parsed = json.loads(text)
    except Exception as exc:
        raise ValueError(f"Malformed JSON in {source_label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Malformed JSON in {source_label}: root must be an object.")
    return parsed
