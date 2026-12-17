"""Shared flow helpers for GameMaker asset creation commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable

from .auto_maintenance import handle_maintenance_failure, run_auto_maintenance, validate_asset_creation_safe
from .base_asset import preflight_asset_destination
from .results import AssetResult
from .utils import find_yyp, load_json, save_json, update_yyp_file, validate_name, validate_parent_path_for_project


def _maintenance_error_keys(result: Any) -> frozenset[str]:
    """One stable key per blocking maintenance finding, so two scans can be compared."""
    keys = {f"json:{path}" for path, ok, _message in result.json_issues if not ok}
    keys |= {
        f"lint:{issue.category}:{issue.file_path}:{issue.message}"
        for issue in result.lint_issues
        if issue.severity == "error"
    }
    keys |= {
        f"path:{issue.asset_path}:{issue.issue_type}:{issue.referenced_folder}"
        for issue in result.path_issues
        if issue.severity == "error"
    }
    keys |= {f"missing:{name}:{path}" for name, path in result.missing_assets}
    keys |= {f"scan:{error}" for error in result.scan_errors}
    if result.degraded_mode:
        keys.add("degraded")
    return frozenset(keys)


def run_pre_creation_maintenance(args: Any, operation: str) -> frozenset[str] | None:
    """Scan the project before a creation and return its blocking findings (None when skipped).

    Problems the project already has do not stop the creation: they are the baseline the
    post-creation scan is compared with, so only a problem the creation adds fails it.
    """
    if getattr(args, "skip_maintenance", False):
        return None
    print("[VALIDATE] Running pre-creation validation...")
    project_root = getattr(args, "project_root", ".")
    pre_result = run_auto_maintenance(project_root, fix_issues=False, verbose=False)
    baseline = _maintenance_error_keys(pre_result)
    if not validate_asset_creation_safe(pre_result):
        print(
            f"[WARN] {operation}: the project already has {len(baseline) or 'some'} issue(s) "
            "(run 'gms maint lint' to list them, 'gms maint fix-issues' to repair); they do not block this change."
        )
    return baseline


def run_post_creation_maintenance(args: Any, operation: str, baseline: frozenset[str] | None = None) -> bool:
    """Fail the creation only for maintenance problems that were not there before it (``baseline``)."""
    if getattr(args, "skip_maintenance", False):
        return True
    print("[MAINT] Running post-creation maintenance...")
    post_result = run_auto_maintenance(
        getattr(args, "project_root", "."),
        fix_issues=False,
        verbose=getattr(args, "maintenance_verbose", True),
    )
    if not post_result.has_errors or not _maintenance_error_keys(post_result) - (baseline or frozenset()):
        print("[OK] Asset created and validated successfully!")
        return True
    return handle_maintenance_failure(operation, post_result)


def validate_named_asset(args: Any, asset_type: str, *, allow_constructor: bool = False) -> None:
    """Validate the standard asset name + parent path pair."""
    if allow_constructor:
        validate_name(args.name, asset_type, allow_constructor=True)
    else:
        validate_name(args.name, asset_type)
    validate_parent_path_for_project(getattr(args, "project_root", Path.cwd()), args.parent_path)


def preflight_asset_creation(args: Any, asset: Any, asset_type: str) -> dict[str, Any]:
    """Return read-only collision evidence for an asset-creation destination."""
    project_root = Path(getattr(args, "project_root", ".")).resolve()
    return preflight_asset_destination(
        project_root,
        asset_type=asset_type,
        folder_prefix=asset.folder_prefix,
        name=args.name,
        operation="create",
    )


def append_room_order_node(project_root: Path, room_name: str, room_path: str) -> bool:
    """Append a new room to RoomOrderNodes, as the GameMaker IDE does on room creation.

    Rooms missing from the room order are not part of the game's room sequence
    (``room_next``/``room_previous``), and a project whose order is empty has no
    startup room.
    """
    yyp_file = find_yyp(Path(project_root).resolve())
    project_data = load_json(yyp_file)
    room_order = project_data.setdefault("RoomOrderNodes", [])
    if not isinstance(room_order, list):
        print("[ERROR] Project RoomOrderNodes must be a list")
        return False
    normalized = room_path.replace("\\", "/").casefold()
    if any(
        isinstance(node, dict)
        and isinstance(node.get("roomId"), dict)
        and str(node["roomId"].get("path", "")).replace("\\", "/").casefold() == normalized
        for node in room_order
    ):
        return True
    room_order.append({"roomId": {"name": room_name, "path": room_path}})
    save_json(project_data, yyp_file)
    print(f"[OK] Added '{room_name}' to RoomOrderNodes")
    return True


def _collision_failure(name: str, asset_type: str, label: str, preflight: dict[str, Any]) -> AssetResult:
    """Say what is already there, so the caller can pick another name or use the existing asset."""
    taken = sorted({str(c.get("path") or c.get("name") or "") for c in preflight.get("collisions") or []} - {""})
    where = f" ({', '.join(taken[:5])})" if taken else ""
    message = (
        preflight.get("error")
        or f"{label} '{name}' already exists in this project{where}. Choose another name; existing assets are "
        "never overwritten."
    )
    print(f"[ERROR] {message}")
    return AssetResult.fail(
        message,
        code="asset_exists",
        error_type="validation_error",
        details={"asset_type": asset_type, "asset_name": name, "collisions": preflight.get("collisions") or []},
    )


def create_project_asset(
    args: Any,
    *,
    asset: Any,
    asset_type: str,
    label: str,
    kwargs: dict[str, Any] | None = None,
    success_message: str | None = None,
    success_lines: Iterable[str] | Callable[[Any], Iterable[str]] = (),
    allow_constructor: bool = False,
) -> Any:
    """Create files for a standard project asset and register it in the .yyp file."""
    initial_preflight = preflight_asset_creation(args, asset, asset_type)
    if not initial_preflight["available"] and initial_preflight.get("replacement_name_required"):
        return _collision_failure(args.name, asset_type, label, initial_preflight)

    # The name and parent are checked first: they fail fast, while maintenance scans the whole project.
    validate_named_asset(args, asset_type, allow_constructor=allow_constructor)
    baseline = run_pre_creation_maintenance(args, f"{label} '{args.name}' creation")

    # Maintenance can change the project, so revalidate immediately before the
    # first write. A stale resolution never permits an overwrite.
    final_preflight = preflight_asset_creation(args, asset, asset_type)
    if not final_preflight["available"]:
        return _collision_failure(args.name, asset_type, label, final_preflight)

    project_root = Path(getattr(args, "project_root", ".")).resolve()
    relative_path = asset.create_files(project_root, args.name, args.parent_path, **(kwargs or {}))
    resource_entry = {"id": {"name": args.name, "path": relative_path}}

    if not update_yyp_file(resource_entry, project_root=project_root):
        print(f"[ERROR] Failed to update .yyp file for {label.lower()} '{args.name}'")
        return False
    if asset_type == "room" and not append_room_order_node(project_root, args.name, relative_path):
        return False

    print(success_message or f"[OK] {label} '{args.name}' created successfully")
    lines = success_lines(args) if callable(success_lines) else success_lines
    for line in lines:
        print(line)

    return run_post_creation_maintenance(args, f"{label} '{args.name}' post-creation", baseline)
