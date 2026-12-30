"""Workspace setup and the read-only check a client can run after reconnecting."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import secrets
import sys
from typing import Any

from .client_registry import SETUP_INSTRUCTIONS
from .doctor_checks import _build_project_boundary_failure, workspace_problems
from .install_support.common import _installed_console_script, _select_gm_project_root
from .install_support.flow import _collect_client_check_state, _run_setup_for_client


def project_code(project: Path, salt: str) -> str:
    # A comparison label, never a credential. Salt the path so we don't publish a stable host identifier.
    identity = os.path.normcase(str(project.resolve()))
    return hashlib.sha256(f"{salt}\0{identity}".encode()).hexdigest()[:16]


def check_connection(
    code: str, project: Path, *, enabled: tuple[str, ...], read_only: bool, ctx: Any
) -> dict[str, Any]:
    from .server.dry_run_policy import _requires_dry_run_for_tool

    parts = code.split(".")
    if len(parts) != 4 or parts[0] not in SETUP_INSTRUCTIONS or parts[1] not in ("read", "edit") or not parts[2]:
        return {"ok": False, "error_code": "invalid_setup_code", "error": "Copy the complete code from gms-mcp setup."}
    client, mode, salt, fingerprint = parts
    if project_code(project, salt) != fingerprint:
        return {"ok": False, "error_code": "wrong_project", "error": "Open the original game folder and reconnect gms."}
    params = ctx.session.client_params if ctx is not None else None
    name = params.client_info.name.lower() if params else ""
    family = "claude" if client == "claude-code" else client
    # The unified CLI includes the configured server name (gms) in its MCP identity.
    unified_cursor = client == "cursor" and name == "grok-shell-gms"
    if not (name.startswith(family) or unified_cursor):
        return {
            "ok": False,
            "error_code": "wrong_client",
            "error": f"Run this check in {client}. {SETUP_INSTRUCTIONS[client]}",
        }
    expected = ("core",) if mode == "read" else ("core", "assets")
    if (
        enabled != expected
        or read_only != (mode == "read")
        or (mode == "edit" and _requires_dry_run_for_tool("gm_safe_delete"))
    ):
        return {
            "ok": False,
            "error_code": "wrong_access",
            "error": f"Stale access settings. {SETUP_INSTRUCTIONS[client]} Check for a second gms entry.",
        }
    return {"ok": True, "client": client, "access": mode}


def _select_client(client: str | None) -> str:
    if not client and sys.stdin and sys.stdin.isatty():
        print("Choose your client")
        for index, choice in enumerate(SETUP_INSTRUCTIONS, 1):
            print(f"  {index}. {choice}")
        client = input("Client number or name: ").strip().lower()
        if client in {str(i) for i in range(1, len(SETUP_INSTRUCTIONS) + 1)}:
            client = list(SETUP_INSTRUCTIONS)[int(client) - 1]
    if client not in SETUP_INSTRUCTIONS:
        raise ValueError("Choose a client with gms-mcp setup codex, cursor or claude-code.")
    return client


def _project_file(workspace: Path) -> Path:
    if workspace in (Path.home().resolve(), *Path.home().resolve().parents):
        raise ValueError("Run setup inside your game folder, not a home or system directory.")
    if not any(p.suffix.lower() == ".yyp" for p in workspace.iterdir()):
        root, options = _select_gm_project_root(
            workspace_root=workspace, requested_root=None, non_interactive=not (sys.stdin and sys.stdin.isatty())
        )
        if root is None:
            reason = "Multiple projects found" if options else "No project found"
            raise ValueError(f"{reason}. Run setup in the folder containing the game's .yyp file.")
        workspace = root
    projects = [p for p in workspace.iterdir() if p.suffix.lower() == ".yyp"]
    if len(projects) != 1 or not projects[0].is_file() or projects[0].is_symlink():
        raise ValueError("Choose a folder containing exactly one regular .yyp file.")
    return projects[0]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gms-mcp setup", description="Connect one game to your client, initially read-only."
    )
    parser.add_argument("client", nargs="?", choices=tuple(SETUP_INSTRUCTIONS))
    parser.add_argument(
        "--edit", action="store_true", help="Enable core edits, builds and asset creation for this project."
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing any files.")
    args = parser.parse_args(argv)
    try:
        client = _select_client(args.client)
        project = _project_file(Path.cwd().resolve())
        root = project.parent
        failure = _build_project_boundary_failure(root, project.name)
        if failure:
            raise ValueError(" ".join([failure.message, *failure.recommendation]))
        launcher = _installed_console_script("gms-mcp")
        if not launcher:
            raise ValueError("Missing gms-mcp launcher. Reinstall the package with pipx reinstall gms-mcp.")
        mode = "edit" if args.edit else "read"
        print(f"Project: {project.relative_to(Path.cwd().resolve())} ({mode})")
        if args.edit:
            print("This enables core edits, builds and asset creation until you run setup again without --edit.")
        result = _run_setup_for_client(
            client=client,
            scope="workspace",
            workspace_root=root,
            gm_project_root=root,
            server_name="gms",
            command=launcher,
            args_prefix=[],
            dry_run=args.dry_run,
            safe_profile=not args.edit,
            onboarding_profile="standard" if args.edit else "safe",
            toolsets="core,assets" if args.edit else "core",
            config_path_override=None,
        )
        if result or args.dry_run:
            return result
        state = _collect_client_check_state(
            client=client, scope="workspace", workspace_root=root, server_name="gms", config_path_override=None
        )
        problems = state.readiness.problems or workspace_problems(state.entry or {}, root)
        if problems:
            raise ValueError(" ".join(problems))
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        print(f"Setup stopped: {exc}", file=sys.stderr)
        return 2

    salt = secrets.token_hex(4)
    code = f"{client}.{mode}.{salt}.{project_code(project, salt)}"
    print(f"Open the folder containing {project.name} as your workspace. {SETUP_INSTRUCTIONS[client]}")
    print("Connection pending. Send the following prompt to your client:")
    print(f'Call gm_project_info with setup_code="{code}". Stop unless setup.ok is true. Confirm the game and access.')
    if args.edit:
        print(
            f"Use only MCP. Create a new script named scr_setup_{salt} with gm_create_script in an existing scripts folder (if absent, ask me which folder to use). "
            "Stop if the name is taken. Use gm_read_asset with include_code=true, then preview gm_safe_delete for that script. "
            "Ask before undoing with dry_run=false. Never force deletion or remove an existing asset."
        )
        print(f"\nRestore read-only access with gms-mcp setup {client} and reconnect.")
    else:
        print(f"\nAfter the check passes, enable editing from the game folder with gms-mcp setup {client} --edit")
    print(f"For connection problems run gms-mcp doctor --client {client} in the game folder.")
    return 0
