from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from typing import Any

from .install_support.common import which_without_cwd
from .update_notifier import (
    InstallMethod,
    check_for_updates,
    detect_install_method,
    get_current_version,
)


def _format_argv(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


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

    result: dict[str, Any] = {
        "ok": True,
        "upgraded": False,
        "check_only": check_only,
        "dry_run": dry_run,
        "method": plan.method,
        "editable": plan.editable,
        "ephemeral": plan.ephemeral,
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

    try:
        argv = resolve_upgrade_argv(plan)
    except (FileNotFoundError, ValueError) as exc:
        result["ok"] = False
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result

    result["resolved_argv"] = argv
    result["resolved_command"] = _format_argv(argv)

    if dry_run:
        result["message"] = f"[DRY-RUN] Would run ({plan.method}): {result['resolved_command']}"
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
            if sys.platform.startswith("win") and plan.method == "pip"
            else f" Try running `{plan.command}` directly."
        )
        result["error"] = f"Upgrade command exited with code {completed.returncode}.{windows_hint}"
        result["message"] = result["error"]
        return result

    result["upgraded"] = True
    result["message"] = f"Upgraded gms-mcp via {plan.method}. Restart any connected MCP clients to use the new version."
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
