from __future__ import annotations

import contextlib
import io
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any

from .project_detection import find_yyp_name, resolve_project_directory
from .update_notifier import get_current_version, get_install_location
from .update_status import get_update_status


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_status(status: str) -> str:
    lowered = status.strip().lower()
    if lowered == "warn":
        return "warning"
    if lowered == "unknown":
        return "info"
    if lowered in {"ok", "warning", "error", "info"}:
        return lowered
    return "info"


def _severity_for_status(status: str, *, fatal: bool = False) -> str:
    normalized = _normalize_status(status)
    if normalized == "error":
        return "fatal" if fatal else "warning"
    if normalized == "warning":
        return "warning"
    return "info"


def _scope_for_health_check(check_id: str) -> str:
    if check_id in {"runtime", "license", "runtime_selection"}:
        return "runtime"
    if check_id in {"environment", "dependencies"}:
        return "environment"
    if check_id == "bridge":
        return "bridge"
    if check_id.startswith("client_"):
        return "client"
    return "project"


@dataclass
class DoctorCheck:
    id: str
    name: str
    scope: str
    status: str
    severity: str
    message: str
    details: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    recommendation: list[str] = field(default_factory=list)
    cached: bool = False
    checked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DoctorReport:
    checks: list[DoctorCheck]
    summary: str
    overall_status: str
    exit_code: int
    command: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        stats = {
            "total": len(self.checks),
            "ok": sum(1 for check in self.checks if check.status == "ok"),
            "warning": sum(1 for check in self.checks if check.status == "warning"),
            "error": sum(1 for check in self.checks if check.status == "error"),
            "info": sum(1 for check in self.checks if check.status == "info"),
        }
        return {
            "schema_version": "1.0.0",
            "generated_at": _utc_now_iso(),
            "ok": self.exit_code == 0,
            "summary": self.summary,
            "overall_status": self.overall_status,
            "exit_code": self.exit_code,
            "command": self.command,
            "stats": stats,
            "checks": [check.to_dict() for check in self.checks],
        }


def _build_package_check() -> DoctorCheck:
    version = get_current_version()
    return DoctorCheck(
        id="package",
        name="package",
        scope="global",
        status="ok",
        severity="info",
        message=f"gms-mcp {version} installed",
        metadata={
            "version": version,
            "python": sys.executable,
            "install_location": get_install_location(),
        },
    )


def _build_project_boundary_failure(project_directory: Path, yyp_name: str | None) -> DoctorCheck | None:
    """Report the entry that makes the MCP server refuse this project, using the server's own check."""
    from gms_helpers.path_safety import find_project_tree_violation

    try:
        found = find_project_tree_violation(project_directory.resolve(strict=True))
    except OSError as exc:
        found = None
        problem = f"the project folder could not be read ({type(exc).__name__})"
    else:
        if found is None:
            return None
        if found.kind == "multiply_linked":
            problem = f"`{found.relative_path}` is a hard link shared with another file"
        else:
            problem = f"`{found.relative_path}` links outside the project folder"
    advice = [
        "Set GM_PROJECT_ROOT to the folder that holds only the GameMaker project (the .yyp and its resource folders).",
        "Or move tooling such as virtual environments, node_modules and build output out of the project folder.",
    ]
    return DoctorCheck(
        id="project_detection",
        name="project",
        scope="project",
        status="error",
        severity=_severity_for_status("error", fatal=True),
        message=(
            f"GameMaker project detected ({yyp_name or 'unknown'}), but the MCP server will refuse to start: {problem}."
        ),
        details=list(advice),
        recommendation=list(advice),
        metadata={
            "project_directory": str(project_directory),
            "yyp": yyp_name,
            "boundary_violation": None if found is None else {"kind": found.kind, "relative_path": found.relative_path},
        },
    )


def _build_project_detection_check(*, project_root: str | None, required: bool) -> tuple[DoctorCheck, Path | None]:
    try:
        root_notice = None
        if project_root is None:
            # Look where the server would: at the GM_PROJECT_ROOT the client passes, not only at
            # the current folder. A setting the client failed to expand is the usual reason a
            # server "works in the terminal" and never connects in the client.
            from .server.project import configured_project_root

            configured, root_notice = configured_project_root()
            project_directory = resolve_project_directory(configured)
        else:
            project_directory = resolve_project_directory(project_root)
        yyp_name = find_yyp_name(project_directory)
        boundary_check = _build_project_boundary_failure(project_directory, yyp_name)
        if boundary_check is not None:
            return boundary_check, project_directory
        return (
            DoctorCheck(
                id="project_detection",
                name="project",
                scope="project",
                status="warning" if root_notice else "ok",
                severity=_severity_for_status("warning" if root_notice else "ok"),
                message=f"GameMaker project detected: {yyp_name or 'unknown'}",
                details=(
                    [
                        root_notice,
                        'In a Claude .mcp.json write "${CLAUDE_PROJECT_DIR:-.}/<folder>" so the setting '
                        "still works where the client does not define that variable.",
                    ]
                    if root_notice
                    else []
                ),
                metadata={
                    "project_directory": str(project_directory),
                    "yyp": yyp_name,
                },
            ),
            project_directory,
        )
    except FileNotFoundError as exc:
        status = "error" if required else "info"
        return (
            DoctorCheck(
                id="project_detection",
                name="project",
                scope="project",
                status=status,
                severity=_severity_for_status(status, fatal=required),
                message="No GameMaker project detected." if not required else f"GameMaker project not found: {exc}",
                recommendation=(
                    [
                        "Run from a workspace with a .yyp file.",
                        "Or pass --project-root to target the GameMaker project directory.",
                    ]
                    if required
                    else []
                ),
                metadata={"error": str(exc)},
            ),
            None,
        )


def _build_updates_check() -> DoctorCheck:
    update_status = get_update_status()
    status = _normalize_status(update_status.status)
    severity = "warning" if update_status.update_available else "info"
    return DoctorCheck(
        id="updates",
        name="updates",
        scope="global",
        status=status,
        severity=severity,
        message=update_status.message,
        metadata=update_status.to_dict(),
        recommendation=[f"Run: {update_status.upgrade_command}"] if update_status.update_available else [],
        cached=update_status.used_cache,
        checked_at=update_status.checked_at,
    )


def _build_health_checks(project_root: str) -> list[DoctorCheck]:
    from gms_helpers.health import gm_mcp_health

    # Runtime discovery also prints its warnings to stderr; the runtime check below carries them,
    # so the report shows each one once.
    with contextlib.redirect_stderr(io.StringIO()):
        result = gm_mcp_health(project_root)
    payload = result.data if isinstance(result.data, dict) else {}
    checks: list[DoctorCheck] = []
    for raw_check in payload.get("checks", []):
        if raw_check.get("id") == "project":
            continue
        raw_id = str(raw_check.get("id") or "health")
        raw_status = _normalize_status(str(raw_check.get("status") or "info"))
        details = raw_check.get("details")
        metadata = raw_check.get("data")
        checks.append(
            DoctorCheck(
                id=f"health_{raw_id}",
                name=raw_id,
                scope=_scope_for_health_check(raw_id),
                status=raw_status,
                severity=_severity_for_status(raw_status, fatal=raw_status == "error"),
                message=str(raw_check.get("summary") or raw_check.get("message") or raw_id),
                details=[str(detail) for detail in details] if isinstance(details, list) else [],
                metadata=metadata if isinstance(metadata, dict) else {},
            )
        )
    return checks


def _build_runtime_selection_check(project_directory: Path) -> DoctorCheck:
    from gms_helpers.runtime_manager import RuntimeManager

    manager = RuntimeManager(project_directory)
    installed = manager.list_installed()
    active = manager.select()
    pinned = manager.get_pinned()
    verify = manager.verify()

    if active is None:
        return DoctorCheck(
            id="runtime_selection",
            name="runtime-selection",
            scope="runtime",
            status="error",
            severity="fatal",
            message="No GameMaker runtimes were discovered.",
            details=list(manager.discovery_diagnostics),
            recommendation=["Install a GameMaker runtime through the IDE."],
            metadata={"count": 0, "pinned_version": pinned},
        )

    status = "ok" if verify.get("ok") else "error"
    if status == "ok" and manager.exposure_warnings:
        status = "warning"
    details = [f"Installed runtimes: {len(installed)}", *manager.discovery_diagnostics]
    if pinned:
        details.append(f"Pinned runtime: {pinned}")
    raw_issues = verify.get("issues")
    issues = [str(issue) for issue in raw_issues] if isinstance(raw_issues, list) else []
    details.extend(issues)
    message = f"Active runtime: {active.version}"
    if status == "error":
        message = f"Active runtime {active.version} is not ready: {issues[0] if issues else 'verification failed.'}"

    return DoctorCheck(
        id="runtime_selection",
        name="runtime-selection",
        scope="runtime",
        status=status,
        severity=_severity_for_status(status, fatal=status == "error"),
        message=message,
        details=details,
        metadata={
            "count": len(installed),
            "active_version": active.version,
            "pinned_version": pinned,
            "verification": verify,
        },
        recommendation=(
            ["Verify the selected runtime in GameMaker and refresh runtimes."]
            if status == "error"
            else ["Restrict the runtime cache to your account, or set GMS_MCP_RUNTIME_ROOT to an owner-only cache."]
            if status == "warning"
            else []
        ),
    )


def _build_bridge_check(project_root: str) -> DoctorCheck:
    from gms_helpers.bridge_installer import get_bridge_status
    from gms_helpers.bridge_server import get_bridge_server

    try:
        install_status = get_bridge_status(project_root)
        server = get_bridge_server(project_root, create=False)
        server_status = server.get_status() if server else {"running": False, "connected": False, "log_count": 0}
    except Exception as exc:
        return DoctorCheck(
            id="bridge",
            name="bridge",
            scope="bridge",
            status="warning",
            severity="warning",
            message=f"Bridge status check failed: {exc}",
            metadata={"error": str(exc)},
        )

    installed = bool(install_status.get("installed"))
    running = bool(server_status.get("running"))
    connected = bool(server_status.get("connected"))
    log_count = int(server_status.get("log_count", 0))

    if connected:
        status = "ok"
        message = "Bridge installed and connected to a running game."
    elif installed and running:
        status = "info"
        message = "Bridge installed and server running, but no game is connected."
    elif installed:
        status = "info"
        message = "Bridge is installed for this project."
    else:
        status = "info"
        message = "Bridge is not installed for this project."

    details = (
        [
            f"Bridge server: {'running' if running else 'not running'}",
            f"Game: {'connected' if connected else 'not connected'}",
            f"Log lines received: {log_count}",
        ]
        if installed
        else []
    )
    return DoctorCheck(
        id="bridge",
        name="bridge",
        scope="bridge",
        status=status,
        severity=_severity_for_status(status),
        message=message,
        details=details,
        metadata={"install_details": install_status, "server_status": server_status},
    )


def _build_codex_client_check(*, workspace_root: Path, server_name: str) -> DoctorCheck:
    from .install_support.client_configs import _collect_codex_check_state

    try:
        state = _collect_codex_check_state(workspace_root=workspace_root, server_name=server_name)
    except (OSError, ValueError, RuntimeError):
        return DoctorCheck(
            id="client_codex",
            name="client-codex",
            scope="client",
            status="error",
            severity="warning",
            message="Cannot read Codex settings.",
            recommendation=[
                "Check .codex/config.toml and the user config.toml for invalid TOML or missing read permission."
            ],
        )
    active_scope = state.get("active", {}).get("scope")
    active_path = state.get("active", {}).get("path")
    ready = bool(state.get("ready"))
    problems = [str(problem) for problem in state.get("problems", [])]

    if active_scope == "none":
        message = f"No Codex MCP entry named '{server_name}' was found."
        status = "warning"
    elif ready:
        message = f"Codex config is ready ({active_scope})."
        status = "ok"
    else:
        message = f"Codex config found but is not ready ({active_scope})."
        status = "warning"

    details = []
    if active_path:
        details.append(f"Active config: {active_path}")
    details.extend(problems)
    return DoctorCheck(
        id="client_codex",
        name="client-codex",
        scope="client",
        status=status,
        severity=_severity_for_status(status),
        message=message,
        details=details,
        metadata=state,
    )


def _workspace_client_checks(*, client: str, workspace_root: Path, server_name: str) -> list[DoctorCheck]:
    from .install_support.flow import _collect_client_check_state

    checks: list[DoctorCheck] = []
    targets = (
        [("claude-code", "workspace"), ("claude-desktop", "global")] if client == "claude" else [(client, "workspace")]
    )
    states = [
        _collect_client_check_state(
            client=target,
            scope=scope,
            workspace_root=workspace_root,
            server_name=server_name,
            config_path_override=None,
        )
        for target, scope in targets
    ]
    for state in states:
        ready = bool(state.readiness.ready)
        if state.readiness.not_applicable:
            status = "info"
            message = f"{state.client} config is not applicable for this scope."
        elif ready:
            status = "ok"
            message = f"{state.client} config is ready."
        elif state.entry is None:
            status = "warning"
            message = f"{state.client} config entry '{state.server_name}' was not found."
        else:
            status = "warning"
            message = f"{state.client} config found but is not ready."

        details = [f"Config path: {state.path}"]
        details.extend(str(problem) for problem in state.readiness.problems)
        checks.append(
            DoctorCheck(
                id=f"client_{state.client.replace('-', '_')}",
                name=f"client-{state.client}",
                scope="client",
                status=status,
                severity=_severity_for_status(status),
                message=message,
                details=details,
                metadata=state.as_dict(),
            )
        )
    return checks


def workspace_problems(entry: dict[str, Any], workspace: Path) -> list[str]:
    """Inspect the configured launcher without ever executing a project's command."""
    import os

    problems = []
    if entry.get("enabled") is False or entry.get("disabled") is True:
        problems.append("The server is disabled. Enable it in the client settings.")
    command = entry.get("command")
    if command == "/usr/bin/env" and entry.get("args"):
        command = entry["args"][0]
    if not isinstance(command, str) or (
        Path(command).is_absolute() and not (Path(command).is_file() and os.access(command, os.X_OK))
    ):
        problems.append("The configured launcher is missing or cannot run. Reinstall gms-mcp and repeat setup.")
    cwd = entry.get("cwd", ".")
    if cwd == "${workspaceFolder}":
        problems.append("Cursor CLI cannot expand this working directory. Repeat setup from the game folder.")
    elif not isinstance(cwd, str) or (workspace / cwd).resolve() != workspace.resolve():
        problems.append("The working directory points to another workspace. Repeat setup in this copy of the game.")
    pin = entry.get("env", {}).get("GM_PROJECT_ROOT", ".")
    if isinstance(pin, str):
        pin = pin.replace("${CLAUDE_PROJECT_DIR:-.}", ".").replace("${workspaceFolder}", ".")
        try:
            directory = (workspace / pin).resolve()
            if not directory.is_relative_to(workspace.resolve()) or not directory.is_dir():
                problems.append(
                    "GM_PROJECT_ROOT does not point inside this workspace. Repeat setup inside the game folder."
                )
        except (OSError, ValueError, RuntimeError):
            problems.append("GM_PROJECT_ROOT is invalid. Repeat setup in the game folder.")
    return problems


def _build_client_checks(*, client: str, workspace_root: Path, server_name: str) -> list[DoctorCheck]:
    from .client_registry import SETUP_INSTRUCTIONS

    if client == "codex":
        checks = [_build_codex_client_check(workspace_root=workspace_root, server_name=server_name)]
    elif client in ("claude", "cursor", "claude-code"):
        checks = _workspace_client_checks(client=client, workspace_root=workspace_root, server_name=server_name)
    else:
        raise ValueError(f"Unsupported client: {client}")

    target = "claude-code" if client == "claude" else client
    check = checks[0]
    if check.status == "ok" and check.metadata["active"]["scope"] == "workspace":
        from .install_support.flow import _collect_client_check_state

        state = _collect_client_check_state(
            client=target,
            scope="workspace",
            workspace_root=workspace_root,
            server_name=server_name,
            config_path_override=None,
        )
        entry = state.entry or {}
        problems = workspace_problems(entry, workspace_root) if state.readiness.ready else state.readiness.problems
        if problems:
            check.details.extend(problems)
            check.status = check.severity = "warning"
            check.message = f"Check the {target} workspace entry."
    if check.status != "ok":
        repair = (
            f"gms-mcp setup {target}"
            if server_name == "gms"
            else (f"gms-mcp-init --client {target} --scope workspace --action app-setup --server-name {server_name}")
        )
        check.recommendation.append(f"From the game folder run {repair} to configure read-only access.")
    check.recommendation.append(SETUP_INSTRUCTIONS[target])
    check.recommendation.append(
        "Confirm the project with gm_project_info in the client. Configuration alone cannot verify a connection."
    )
    return checks


def _resolve_workspace_root(*, project_root: str | None, resolved_project: Path | None) -> Path:
    if project_root is not None:
        project_root_str = str(project_root).strip()
        if project_root_str and project_root_str != ".":
            candidate = Path(project_root_str).expanduser()
            if not candidate.is_absolute():
                candidate = (Path.cwd() / candidate).resolve()
            if candidate.is_file():
                candidate = candidate.parent

            markers = (".codex", ".cursor", ".vscode", ".claude-plugin", ".mcp.json")
            stop_at = candidate.parent
            for current in [candidate, *candidate.parents]:
                if current == stop_at:
                    break
                if any((current / marker).exists() for marker in markers):
                    return current
            return candidate

    return Path.cwd()


def _overall_status(checks: list[DoctorCheck]) -> str:
    if any(check.status == "error" for check in checks):
        return "error"
    if any(check.status == "warning" for check in checks):
        return "warning"
    if any(check.status == "ok" for check in checks):
        return "ok"
    return "info"


def _build_summary(checks: list[DoctorCheck]) -> str:
    errors = sum(1 for check in checks if check.status == "error")
    warnings = sum(1 for check in checks if check.status == "warning")
    if errors:
        return f"{errors} error(s), {warnings} warning(s)"
    if warnings:
        return f"{warnings} warning(s)"
    return "healthy"


def build_doctor_report(
    *,
    project: bool = False,
    full: bool = False,
    client: str | None = None,
    project_root: str | None = None,
    server_name: str = "gms",
) -> dict[str, Any]:
    checks: list[DoctorCheck] = []
    checks.append(_build_package_check())

    project_required = project or full or bool(project_root)
    project_check, resolved_project = _build_project_detection_check(
        project_root=project_root,
        required=project_required,
    )
    checks.append(project_check)
    checks.append(_build_updates_check())

    if resolved_project is not None and project_required:
        checks.extend(_build_health_checks(str(resolved_project)))
        if full:
            checks.append(_build_runtime_selection_check(resolved_project))
            checks.append(_build_bridge_check(str(resolved_project)))

    if client is not None:
        workspace_root = _resolve_workspace_root(project_root=project_root, resolved_project=resolved_project)
        checks.extend(
            _build_client_checks(
                client=client,
                workspace_root=workspace_root,
                server_name=server_name,
            )
        )

    overall_status = _overall_status(checks)
    report = DoctorReport(
        checks=checks,
        summary=_build_summary(checks),
        overall_status=overall_status,
        exit_code=2 if overall_status == "error" else 0,
        command={
            "project": project,
            "full": full,
            "client": client,
            "project_root": project_root,
            "server_name": server_name,
        },
    )
    return report.to_dict()
