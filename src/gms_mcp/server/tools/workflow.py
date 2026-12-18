from __future__ import annotations

import argparse
from pathlib import PurePosixPath
from typing import Annotated, Any, Dict

from mcp.server.mcpserver import Resolve

from ..dispatch import _run_for_data, _run_with_fallback
from ..dry_run_policy import _dry_run_policy_blocked_result, _requires_dry_run_for_tool
from ..mcp_types import Context
from ..project import ProjectAccessError, _ensure_cli_on_sys_path, _resolve_project_directory, _resolve_repo_root
from ..resolution import ResolutionRuntime
from ..tool_types import DeletableAssetType, OutputMode

SafeDeleteResolution = Any
WorkflowDuplicateNameResolution = Any
WorkflowRenameNameResolution = Any


def _room_instances(project_directory: Any, object_name: str, dependencies: Any) -> Dict[str, list[str]]:
    """The instances of the object placed in each room that refers to it, so the next call needs no lookup."""
    from gms_helpers.introspection import _iter_room_layers, read_asset_yy

    placed: Dict[str, list[str]] = {}
    seen: set[str] = set()
    for dependency in dependencies if isinstance(dependencies, list) else []:
        if not isinstance(dependency, dict) or dependency.get("asset_type") != "room":
            continue
        room_name = str(dependency.get("asset_name"))
        if room_name in seen:
            continue
        seen.add(room_name)
        room = read_asset_yy(project_directory, str(dependency.get("asset_path") or room_name))
        if not isinstance(room, dict):
            continue
        instances = [
            str(item.get("name"))
            for layer in _iter_room_layers(room.get("layers", []))
            if isinstance(layer, dict)
            for item in layer.get("instances") or []
            if isinstance(item, dict)
            and isinstance(item.get("objectId"), dict)
            and item["objectId"].get("name") == object_name
        ]
        if instances:
            placed[room_name] = instances
    return placed


def _public_safe_delete(result: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """The safe-delete result once: dependencies grouped, without the preflight copies of it."""
    from gms_helpers.dense import links_by_relation

    public = {
        key: value
        for key, value in result.items()
        # asset_type and asset_name are the call's own arguments; preflight and revalidation repeat the rest.
        if key not in {"preflight", "revalidation", "asset_type", "asset_name"}
        and not (key in {"force", "blocked"} and value is False)
        and not (key == "warnings" and not value)
    }
    dependencies = result.get("dependencies")
    if isinstance(dependencies, list):
        public["dependencies"] = links_by_relation(dependencies, name="asset_name", kind="asset_type")
    if result.get("blocked"):
        advice = (
            "Remove what refers to it first (a room placement: gm_room_instance_remove; code: edit it), "
            "or pass force=true, which also removes its room placements and collision events (with their code) "
            "and leaves GML code that names it unresolved; preview force=true first to see each change."
        )
        # `next` says what the blocked-deletion warning said.
        public["warnings"] = [w for w in public.get("warnings", []) if not str(w).startswith("Deletion blocked")]
        if not public["warnings"]:
            del public["warnings"]
        if dry_run:
            # A preview that finds dependencies has done its job; it is not a failed call.
            public.update(ok=True, would_be_blocked=True, next=advice)
            public.pop("blocked", None)
        else:
            public.update(ok=False, error="Safe delete blocked by dependencies", next=advice)
    return public


def register(mcp: Any, ContextType: Any, resolution_runtime: ResolutionRuntime) -> None:
    globals()["Context"] = ContextType
    from ..resolution import NameCollisionDecision, SafeDeleteDecision

    globals()["NameCollisionDecision"] = NameCollisionDecision
    globals()["SafeDeleteDecision"] = SafeDeleteDecision

    async def resolve_safe_delete_decision(
        ctx: Context,
        asset_type: DeletableAssetType,
        asset_name: str,
        force: bool = False,
        dry_run: bool = True,
        project_root: str = ".",
    ):
        try:
            return await resolution_runtime.safe_delete_resolver("gm_safe_delete")(
                asset_type, asset_name, force, dry_run, project_root, ctx
            )
        except ProjectAccessError:
            return SafeDeleteDecision(action="cancel")

    def workflow_name_resolution(tool_name: str) -> Any:
        resolver = resolution_runtime.name_collision_resolver(tool_name)

        async def resolve_workflow_name(ctx: Context, asset_path: str, new_name: str, project_root: str = "."):
            if tool_name == "gm_workflow_rename":
                from gms_helpers.workflow import rename_target_problem

                if rename_target_problem(PurePosixPath(asset_path.replace("\\", "/")).stem, new_name.strip()):
                    # The asset collides only with itself; argument validation explains why that fails.
                    return None
            try:
                return await resolver(new_name, project_root, ctx)
            except ProjectAccessError:
                return None

        return Annotated[NameCollisionDecision, Resolve(resolve_workflow_name)]

    globals()["SafeDeleteResolution"] = Annotated[SafeDeleteDecision, Resolve(resolve_safe_delete_decision)]
    globals()["WorkflowDuplicateNameResolution"] = workflow_name_resolution("gm_workflow_duplicate")
    globals()["WorkflowRenameNameResolution"] = workflow_name_resolution("gm_workflow_rename")

    # -----------------------------
    # Workflow tools
    # -----------------------------
    @mcp.tool()
    def gm_safe_delete(
        asset_type: DeletableAssetType,
        asset_name: str,
        force: bool = False,
        dry_run: bool = True,
        project_root: str = ".",
        resolution: SafeDeleteResolution = None,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Delete an asset after checking what still refers to it. Extensions are not supported.

        The default (`dry_run=true`) only previews: `dependencies` maps relation to type to every
        asset whose data or code names this one, and `room_instances` each room's placements of an
        object. `dry_run=false` deletes it and its registration when nothing refers to it, and is
        refused while something does. Remove those references first (a room placement with
        gm_room_instance_remove), or pass `force=true` to delete anyway: that removes its room
        placements and collision events with their code files and clears optional sprite and parent
        fields (a forced preview lists them in `detached_references` and `deleted_code_files`); GML
        code that names it is not rewritten.
        """
        _ = ctx
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.workflow import safe_delete_asset

        if not dry_run and _requires_dry_run_for_tool("gm_safe_delete"):
            return _dry_run_policy_blocked_result(
                "gm_safe_delete",
                "Use dry_run=true, add gm_safe_delete to GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST, or unset GMS_MCP_REQUIRE_DRY_RUN for this session.",
            )

        project_directory = _resolve_project_directory(project_root)
        if resolution.action == "cancel":
            return {"ok": False, "cancelled": True, "message": "Safe delete cancelled; no changes were made."}
        effective_force = resolution.action == "force"
        cached_preflight = resolution_runtime.consume_safe_delete_preflight(
            project_directory,
            asset_type,
            asset_name,
            force=effective_force,
        )
        safe_delete_kwargs: Dict[str, Any] = {
            "project_root": project_directory,
            "asset_type": asset_type,
            "asset_name": asset_name,
            "force": effective_force,
            "dry_run": dry_run,
        }
        if cached_preflight is not None:
            safe_delete_kwargs["preflight"] = cached_preflight
        result = safe_delete_asset(**safe_delete_kwargs)
        public = _public_safe_delete(result, dry_run=dry_run)
        placed = (
            _room_instances(project_directory, asset_name, result.get("dependencies")) if asset_type == "object" else {}
        )
        if placed:
            public["room_instances"] = placed
            public["remove_with"] = "gm_room_instance_remove(room_name=<room>, instance_id=<each instance>)"
        return public

    @mcp.tool()
    async def gm_workflow_duplicate(
        asset_path: str,
        new_name: str,
        resolution: WorkflowDuplicateNameResolution = None,
        yes: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Duplicate an asset (.yy path relative to project root)."""
        if resolution is not None:
            if resolution.action != "rename" or not resolution.replacement_name:
                return {
                    "ok": False,
                    "cancelled": resolution.action == "cancel",
                    "message": "A replacement name is required; existing assets are never overwritten.",
                }
            new_name = resolution.replacement_name
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.workflow_commands import handle_workflow_duplicate

        args = argparse.Namespace(asset_path=asset_path, new_name=new_name, yes=yes, project_root=project_root)
        cli_args = ["workflow", "duplicate"]
        if yes:
            cli_args.append("--yes")
        cli_args.extend(["--", asset_path, new_name])

        return await _run_with_fallback(
            direct_handler=handle_workflow_duplicate,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_workflow_rename(
        asset_path: str,
        new_name: str,
        resolution: WorkflowRenameNameResolution = None,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Rename an asset (.yy path relative to project root)."""
        if resolution is not None:
            if resolution.action != "rename" or not resolution.replacement_name:
                return {
                    "ok": False,
                    "cancelled": resolution.action == "cancel",
                    "message": "A replacement name is required; existing assets are never overwritten.",
                }
            new_name = resolution.replacement_name
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.workflow_commands import handle_workflow_rename

        args = argparse.Namespace(asset_path=asset_path, new_name=new_name, project_root=project_root)
        cli_args = ["workflow", "rename", "--", asset_path, new_name]

        return await _run_with_fallback(
            direct_handler=handle_workflow_rename,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_workflow_swap_sprite(
        asset_path: str,
        png: str,
        frame: int = 0,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Replace a sprite frame's PNG source.

        Args:
            asset_path: Sprite name or its .yy path relative to project root
            png: Replacement PNG inside the project (relative to project root, or absolute)
            frame: Frame index to replace (0-indexed, default: 0)
        """
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.workflow_commands import handle_workflow_swap_sprite

        args = argparse.Namespace(asset_path=asset_path, png=png, frame=frame, project_root=project_root)
        cli_args = ["workflow", "swap-sprite", "--frame", str(frame), "--", asset_path, png]

        return await _run_with_fallback(
            direct_handler=handle_workflow_swap_sprite,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    # -----------------------------
    # Sprite frame tools
    # -----------------------------
    @mcp.tool()
    async def gm_sprite_add_frame(
        sprite_path: str,
        position: int = -1,
        source_png: str = "",
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Add a frame to an existing sprite.

        Args:
            sprite_path: Sprite name or its .yy path relative to project root
            position: Insert position (0-indexed, -1 = append at end)
            source_png: Optional PNG inside the project, relative or absolute (creates blank if empty)
        """
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.sprite_commands import handle_sprite_add_frame

        args = argparse.Namespace(
            sprite_path=sprite_path,
            position=position,
            source=source_png if source_png else None,
            project_root=project_root,
        )
        cli_args = ["sprite-frames", "add", "--position", str(position)]
        if source_png:
            cli_args.extend(["--source", source_png])
        cli_args.extend(["--", sprite_path])

        return await _run_with_fallback(
            direct_handler=handle_sprite_add_frame,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_sprite_remove_frame(
        sprite_path: str,
        position: int,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Remove a frame from an existing sprite.

        Args:
            sprite_path: Sprite name or its .yy path relative to project root
            position: Frame index to remove (0-indexed)
        """
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.sprite_commands import handle_sprite_remove_frame

        args = argparse.Namespace(sprite_path=sprite_path, position=position, project_root=project_root)
        cli_args = ["sprite-frames", "remove", "--", sprite_path, str(position)]

        return await _run_with_fallback(
            direct_handler=handle_sprite_remove_frame,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_sprite_duplicate_frame(
        sprite_path: str,
        source_position: int,
        target_position: int = -1,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Duplicate an existing frame within a sprite.

        Args:
            sprite_path: Sprite name or its .yy path relative to project root
            source_position: Frame index to duplicate (0-indexed)
            target_position: Where to insert duplicate (-1 = after source)
        """
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.sprite_commands import handle_sprite_duplicate_frame

        args = argparse.Namespace(
            sprite_path=sprite_path, source_position=source_position, target=target_position, project_root=project_root
        )
        cli_args = [
            "sprite-frames",
            "duplicate",
            "--target",
            str(target_position),
            "--",
            sprite_path,
            str(source_position),
        ]

        return await _run_with_fallback(
            direct_handler=handle_sprite_duplicate_frame,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_sprite_import_strip(
        name: str,
        source: str,
        parent_path: str = "",
        layout: str = "horizontal",
        frame_width: int = 0,
        frame_height: int = 0,
        columns: int = 0,
        frame_count: int = 0,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Import a PNG strip or sheet (source, a PNG inside the project) as a new sprite called name.

        layout: "horizontal", "vertical" or "grid". frame_width, frame_height and columns (grid
        only) are detected when 0; a strip without them is read as square frames, so pass
        frame_count (or the frame size) when its frames are not square. On a grid, frame_count
        keeps only the first frame_count cells. parent_path: an existing folder; default the
        Sprites folder.
        """
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.sprite_commands import handle_sprite_import_strip

        args = argparse.Namespace(
            name=name,
            source=source,
            parent_path=parent_path,
            layout=layout,
            frame_width=frame_width if frame_width > 0 else None,
            frame_height=frame_height if frame_height > 0 else None,
            columns=columns if columns > 0 else None,
            frame_count=frame_count if frame_count > 0 else None,
            project_root=project_root,
        )
        cli_args = ["sprite-frames", "import-strip", "--parent-path", parent_path, "--layout", layout]
        if frame_width > 0:
            cli_args.extend(["--frame-width", str(frame_width)])
        if frame_height > 0:
            cli_args.extend(["--frame-height", str(frame_height)])
        if columns > 0:
            cli_args.extend(["--columns", str(columns)])
        if frame_count > 0:
            cli_args.extend(["--frame-count", str(frame_count)])
        cli_args.extend(["--", name, source])

        return await _run_with_fallback(
            direct_handler=handle_sprite_import_strip,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )

    @mcp.tool()
    async def gm_sprite_frame_count(
        sprite_path: str,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Return the frame count for a sprite (`sprite_path` is its project-relative .yy path)."""
        _ = ctx
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.sprite_commands import dense_sprite_frame_count, handle_sprite_frame_count

        return await _run_for_data(
            direct_handler=handle_sprite_frame_count,
            direct_args=argparse.Namespace(sprite_path=sprite_path, project_root=project_root),
            project_root=project_root,
            tool_name="sprite-frames-count",
            cli_args=["sprite-frames", "count", "--", sprite_path],
            shape=dense_sprite_frame_count,
        )
