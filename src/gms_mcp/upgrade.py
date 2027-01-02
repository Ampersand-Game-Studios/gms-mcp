from __future__ import annotations

import argparse
import base64
import importlib
import json
import ntpath
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from .install_support.common import which_without_cwd
from .update_notifier import (
    PACKAGE_NAME,
    InstallMethod,
    _is_newer,
    check_for_updates,
    detect_install_method,
    get_current_version,
)

UV_TOOL_UNPIN_COMMAND = f"uv tool install {PACKAGE_NAME}@latest"
UV_TOOL_UNPIN_ARGV = ("uv", "tool", "install", f"{PACKAGE_NAME}@latest")
_WINDOWS_ENTRYPOINT_STEMS = ("gms", "gms-mcp", "gms-mcp-init")


def _windows_upgrade_log_path() -> Path:
    return Path.home() / ".gms-mcp" / "doctor" / "upgrade.log"


def _is_trusted_system_root(system_root: str | None) -> bool:
    if not system_root:
        return False
    if bool(ntpath.splitdrive(system_root)[0]) and ntpath.isabs(system_root):
        return True
    return os.name != "nt" and Path(system_root).is_absolute()


def _resolve_windows_powershell() -> str | None:
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if _is_trusted_system_root(system_root):
        assert system_root is not None
        candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        try:
            info = candidate.lstat()
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            return str(candidate)
    return which_without_cwd("powershell") or which_without_cwd("pwsh")


def _prepare_windows_upgrade_log_path() -> Path:
    from gms_helpers.exceptions import ValidationError
    from gms_helpers.path_safety import is_link_or_junction, private_directory

    log_path = _windows_upgrade_log_path()
    try:
        log_dir = private_directory(log_path.parent)
    except ValidationError as exc:
        raise OSError(str(exc)) from exc
    candidate = log_dir / log_path.name
    try:
        info = candidate.lstat()
    except FileNotFoundError:
        return candidate
    if is_link_or_junction(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"Refusing unsafe Windows upgrade log path: {candidate}")
    return candidate


def _build_windows_handoff_script(argv: list[str], *, pid: int, ppid: int, log_path: Path) -> str:
    payload = {"exe": argv[0], "args": argv[1:]}
    payload_b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    log_b64 = base64.b64encode(str(log_path).encode("utf-8")).decode("ascii")
    stems = ", ".join(f"'{stem}'" for stem in _WINDOWS_ENTRYPOINT_STEMS)
    return (
        "$ErrorActionPreference = 'Continue'\n"
        f"$waitPids = @({pid})\n"
        f"$ppid = {ppid}\n"
        "if ($ppid -gt 0) {\n"
        "    $parent = Get-Process -Id $ppid -ErrorAction SilentlyContinue\n"
        f"    if ($parent -and ($parent.ProcessName.ToLowerInvariant() -in @({stems}))) {{\n"
        "        $waitPids += $ppid\n"
        "    }\n"
        "}\n"
        "$deadline = [DateTime]::UtcNow.AddSeconds(15)\n"
        "while ([DateTime]::UtcNow -lt $deadline) {\n"
        "    $alive = $false\n"
        "    foreach ($id in $waitPids) {\n"
        "        if (Get-Process -Id $id -ErrorAction SilentlyContinue) { $alive = $true; break }\n"
        "    }\n"
        "    if (-not $alive) { break }\n"
        "    Start-Sleep -Milliseconds 100\n"
        "}\n"
        f"$specJson = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload_b64}'))\n"
        "$spec = $specJson | ConvertFrom-Json\n"
        f"$logFile = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{log_b64}'))\n"
        "$exe = [string]$spec.exe\n"
        "$rest = @($spec.args | ForEach-Object { [string]$_ })\n"
        "try {\n"
        "    & $exe @rest *>&1 | Out-File -FilePath $logFile -Encoding utf8\n"
        '    "EXIT_CODE=$LASTEXITCODE" | Out-File -FilePath $logFile -Encoding utf8 -Append\n'
        "} catch {\n"
        "    $_ | Out-String | Out-File -FilePath $logFile -Encoding utf8 -Append\n"
        "}\n"
    )


def _launch_windows_detached_upgrade(argv: list[str]) -> tuple[Path, int]:
    """Spawn a detached PowerShell helper that waits for gms.exe/python.exe to exit before upgrading."""
    powershell = _resolve_windows_powershell()
    if powershell is None:
        raise FileNotFoundError("PowerShell was not found on PATH to schedule a detached Windows upgrade.")
    log_path = _prepare_windows_upgrade_log_path()
    script = _build_windows_handoff_script(
        argv,
        pid=os.getpid(),
        ppid=os.getppid(),
        log_path=log_path,
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    base_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    cmd = [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(log_path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=base_flags | breakaway_flag,
        )
    except PermissionError:
        proc = subprocess.Popen(
            cmd,
            cwd=str(log_path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=base_flags,
        )
    return log_path, proc.pid


def _format_argv(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


def _is_exact_pin(specifier: str | None) -> bool:
    if not specifier:
        return False
    return any(clause.strip().startswith("==") for clause in specifier.split(","))


def _has_restrictive_pin(specifier: str | None) -> bool:
    if not specifier:
        return False
    for clause in specifier.split(","):
        stripped = clause.strip()
        if stripped.startswith(("==", "<=", "<", "~=", "!=")):
            return True
    return False


def _read_installed_version_from_tool_dir(tool_dir: str | None) -> str | None:
    if not tool_dir:
        return None
    root = Path(tool_dir)
    if not root.is_dir():
        return None
    patterns = (
        "lib/python*/site-packages/gms_mcp-*.dist-info/METADATA",
        "Lib/site-packages/gms_mcp-*.dist-info/METADATA",
    )
    for pattern in patterns:
        for metadata_path in sorted(root.glob(pattern)):
            try:
                for line in metadata_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        break
                    if line.lower().startswith("version:"):
                        parsed = line.split(":", 1)[1].strip()
                        if parsed:
                            return parsed
            except OSError:
                continue
    return None


def _get_installed_version_after_upgrade(plan: InstallMethod) -> str:
    importlib.invalidate_caches()
    if plan.tool_dir:
        tool_path = Path(plan.tool_dir)
        same_env = False
        try:
            same_env = bool(sys.prefix) and Path(sys.prefix).resolve() == tool_path.resolve()
        except OSError:
            same_env = False
        if same_env:
            ver = get_current_version()
            if ver != "0.0.0":
                return ver
            return _read_installed_version_from_tool_dir(plan.tool_dir) or ver
        from_tool_dir = _read_installed_version_from_tool_dir(plan.tool_dir)
        if from_tool_dir is not None:
            return from_tool_dir
    return get_current_version()


def resolve_upgrade_argv(plan: InstallMethod) -> list[str]:
    """Resolve the package manager binary for an upgrade plan without CWD lookup."""
    argv = list(plan.argv)
    if not argv:
        raise ValueError("Upgrade plan has no command to execute.")
    if plan.method == "pip":
        return argv
    executable = which_without_cwd(argv[0])
    if executable is None:
        raise FileNotFoundError(f"Package manager '{argv[0]}' was not found on PATH. Run `{plan.command}` manually.")
    argv[0] = executable
    return argv


def run_upgrade(
    *,
    check_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Check for and optionally execute an in-place gms-mcp upgrade."""
    current = get_current_version()
    plan = detect_install_method()
    update_info = check_for_updates(force_refresh=not dry_run, persist=not dry_run)
    latest = str(update_info.get("latest_version") or current)
    update_available = bool(update_info.get("update_available"))
    check_status = str(update_info.get("status") or "unknown")
    pinned_specifier = plan.pinned_specifier if plan.method == "uv-tool" else None

    result: dict[str, Any] = {
        "ok": True,
        "upgraded": False,
        "check_only": check_only,
        "dry_run": dry_run,
        "method": plan.method,
        "editable": plan.editable,
        "ephemeral": plan.ephemeral,
        "pinned_specifier": pinned_specifier,
        "current_version": current,
        "latest_version": latest,
        "update_available": update_available,
        "check_status": check_status,
        "upgrade_command": plan.command,
        "message": "",
    }

    if plan.ephemeral:
        result["message"] = (
            "gms-mcp is running in an ephemeral uvx environment; nothing is installed in place. "
            f"Launch the latest release with `{plan.command}`."
        )
        return result

    if plan.editable and not force:
        result["message"] = (
            "gms-mcp is installed in editable mode from a local source checkout. "
            "Update with `git pull` (or pass `--force` to run the package manager upgrade anyway)."
        )
        return result

    if check_only:
        if update_available:
            if plan.method == "uv-tool" and _is_exact_pin(pinned_specifier):
                result["upgrade_command"] = UV_TOOL_UNPIN_COMMAND
                result["message"] = (
                    f"Update available ({plan.method}, pinned {pinned_specifier}): {current} -> {latest}. "
                    f"Reinstall unpinned with `{UV_TOOL_UNPIN_COMMAND}` or run `gms upgrade --force`."
                )
            else:
                result["message"] = (
                    f"Update available ({plan.method}): {current} -> {latest}. Run `gms upgrade` or `{plan.command}`."
                )
        elif check_status == "unknown":
            result["message"] = (
                f"Unable to check PyPI/GitHub right now (current: {current}, method: {plan.method}). "
                f"You can still upgrade directly with `{plan.command}`."
            )
        else:
            result["message"] = f"gms-mcp {current} is already up to date ({plan.method})."
        return result

    if not force and check_status != "unknown" and not update_available:
        result["message"] = f"gms-mcp {current} is already up to date ({plan.method})."
        return result

    effective_plan = plan
    if plan.method == "uv-tool" and _is_exact_pin(pinned_specifier) and not force:
        result["ok"] = False
        result["installed_version"] = current
        result["upgrade_command"] = UV_TOOL_UNPIN_COMMAND
        result["error"] = (
            f"gms-mcp is pinned to `{pinned_specifier}` in uv-tool, so `{plan.command}` will not upgrade past "
            f"{current}. Reinstall unpinned with `{UV_TOOL_UNPIN_COMMAND}` or run `gms upgrade --force`."
        )
        result["message"] = result["error"]
        return result
    if plan.method == "uv-tool" and _has_restrictive_pin(pinned_specifier) and force:
        effective_plan = InstallMethod(
            method=plan.method,
            command=UV_TOOL_UNPIN_COMMAND,
            argv=UV_TOOL_UNPIN_ARGV,
            editable=plan.editable,
            ephemeral=plan.ephemeral,
            pinned_specifier=plan.pinned_specifier,
            tool_dir=plan.tool_dir,
        )
        result["upgrade_command"] = UV_TOOL_UNPIN_COMMAND

    try:
        argv = resolve_upgrade_argv(effective_plan)
    except (FileNotFoundError, ValueError) as exc:
        result["ok"] = False
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result

    result["resolved_argv"] = argv
    result["resolved_command"] = _format_argv(argv)

    if dry_run:
        result["message"] = f"[DRY-RUN] Would run ({effective_plan.method}): {result['resolved_command']}"
        return result

    if sys.platform.startswith("win"):
        try:
            log_path, helper_pid = _launch_windows_detached_upgrade(argv)
        except OSError as exc:
            result["ok"] = False
            result["error"] = (
                f"Failed to start detached Windows upgrade: {exc}. "
                f"Close running gms/gms-mcp processes and run `{effective_plan.command}` directly."
            )
            result["message"] = result["error"]
            return result
        result["scheduled"] = True
        result["helper_pid"] = helper_pid
        result["log_file"] = str(log_path)
        target_label = f"{current} -> {latest}" if update_available else current
        result["message"] = (
            f"Scheduled Windows upgrade ({target_label}) via {effective_plan.method} after gms exits "
            f"(log: {log_path}). Wait a few seconds, then run `gms --version` to verify and restart "
            "any connected MCP clients."
        )
        return result

    try:
        completed = subprocess.run(argv, check=False)
    except OSError as exc:
        result["ok"] = False
        result["error"] = str(exc)
        result["message"] = f"Failed to start upgrade command `{result['resolved_command']}`: {exc}"
        return result

    result["returncode"] = completed.returncode
    if completed.returncode != 0:
        result["ok"] = False
        windows_hint = (
            f" On Windows, close running gms/gms-mcp processes and run `{effective_plan.command}` directly."
            if sys.platform.startswith("win")
            else f" Try running `{effective_plan.command}` directly."
        )
        result["error"] = f"Upgrade command exited with code {completed.returncode}.{windows_hint}"
        result["message"] = result["error"]
        return result

    installed_after = _get_installed_version_after_upgrade(effective_plan)
    result["installed_version"] = installed_after

    if _is_newer(installed_after, current):
        result["upgraded"] = True
        result["message"] = (
            f"Upgraded gms-mcp from {current} to {installed_after} via {effective_plan.method}. "
            "Restart any connected MCP clients to use the new version."
        )
        return result

    if update_available:
        result["ok"] = False
        if effective_plan.method == "uv-tool" and pinned_specifier:
            result["upgrade_command"] = UV_TOOL_UNPIN_COMMAND
            result["error"] = (
                f"Upgrade command `{result['resolved_command']}` exited with code 0, but gms-mcp remained at "
                f"{installed_after} instead of upgrading to {latest} (constrained by uv-tool requirement "
                f"`{pinned_specifier}`). Reinstall unpinned with `{UV_TOOL_UNPIN_COMMAND}` or run "
                "`gms upgrade --force`."
            )
        elif effective_plan.method == "uv-tool":
            result["error"] = (
                f"Upgrade command `{result['resolved_command']}` exited with code 0, but gms-mcp remained at "
                f"{installed_after} instead of upgrading to {latest}. If gms-mcp is pinned in uv-tool, "
                f"reinstall unpinned with `{UV_TOOL_UNPIN_COMMAND}`."
            )
        else:
            result["error"] = (
                f"Upgrade command `{result['resolved_command']}` exited with code 0, but gms-mcp remained at "
                f"{installed_after} instead of upgrading to {latest}. Check for version pins, constraints, or "
                f"package index caches, or run `{effective_plan.command}` directly."
            )
        result["message"] = result["error"]
        return result

    if effective_plan.method == "uv-tool" and _has_restrictive_pin(pinned_specifier) and not force:
        result["ok"] = False
        result["upgrade_command"] = UV_TOOL_UNPIN_COMMAND
        result["error"] = (
            f"gms-mcp remained at {installed_after} (constrained by uv-tool requirement `{pinned_specifier}`). "
            f"Reinstall unpinned with `{UV_TOOL_UNPIN_COMMAND}` or run `gms upgrade --force`."
        )
        result["message"] = result["error"]
        return result

    result["message"] = (
        f"gms-mcp remained at {installed_after} ({effective_plan.method}); no newer version was installed."
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gms-mcp upgrade",
        description="Upgrade gms-mcp using the active environment's package manager.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether a newer version is available without upgrading.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the detected install method and command without running it.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run the upgrade command even if already on the latest version or editable install.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON output.",
    )
    args = parser.parse_args(argv)
    result = run_upgrade(check_only=args.check, dry_run=args.dry_run, force=args.force)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        stream = sys.stdout if result["ok"] else sys.stderr
        print(result["message"], file=stream)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
