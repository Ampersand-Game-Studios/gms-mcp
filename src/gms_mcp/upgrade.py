from __future__ import annotations

import argparse
import importlib
import json
import shlex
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
            f" On Windows, close running gms/gms-mcp processes and run `{result['resolved_command']}` directly."
            if sys.platform.startswith("win") and effective_plan.method == "pip"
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
