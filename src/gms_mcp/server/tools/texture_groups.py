from __future__ import annotations

import copy
from typing import Annotated, Any, Dict, List, Optional

from mcp.server.mcpserver import Resolve

from ..dry_run_policy import _dry_run_policy_blocked_result, _requires_dry_run_for_tool
from ..mcp_types import Context
from ..project import ProjectAccessError, _resolve_project_directory
from ..resolution import ResolutionRuntime

TextureGroupDeleteResolution = Any


def _group_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    """What a texture-group listing says about one asset, besides which asset it is."""
    settings: Dict[str, Any] = {"group": row.get("top_level_group")}
    if row.get("config_groups"):
        settings["configs"] = row["config_groups"]
    if row.get("where"):
        settings["where"] = row["where"]
    return settings


def _dense_texture_groups(groups: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Texture groups with the settings most of them share stated once, as `defaults`."""
    from gms_helpers.dense import shared_fields

    # "%Name" is the file format's second copy of the name.
    records = [
        {key: value for key, value in group.items() if not (key == "%Name" and value == group.get("name"))}
        for group in groups
    ]
    defaults, rows = shared_fields(records)
    return {"defaults": defaults, "texture_groups": rows} if defaults else {"texture_groups": rows}


def register(mcp: Any, ContextType: Any, resolution_runtime: ResolutionRuntime) -> None:
    globals()["Context"] = ContextType
    from ..resolution import TextureGroupDecision

    globals()["TextureGroupDecision"] = TextureGroupDecision

    async def resolve_texture_group_delete(
        ctx: Context, name: str, reassign_to: str | None = None, dry_run: bool = True, project_root: str = "."
    ):
        try:
            return await resolution_runtime.texture_group_resolver("gm_texture_group_delete")(
                name, reassign_to, dry_run, project_root, ctx
            )
        except ProjectAccessError:
            return TextureGroupDecision(action="cancel")

    globals()["TextureGroupDeleteResolution"] = Annotated[TextureGroupDecision, Resolve(resolve_texture_group_delete)]

    # -----------------------------
    # Texture group tools
    # -----------------------------

    @mcp.tool()
    def gm_texture_group_list(
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        List texture groups and available configs.

        `defaults` holds the settings most groups share; each group lists its name and only the
        settings that differ (and, under "unset", any default it lacks).
        """
        _ = ctx
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.project import get_project_configs, get_texture_groups_list, load_project_yyp

        yyp_path, yyp_data = load_project_yyp(project_directory, for_writing=False)
        configs = get_project_configs(yyp_data)
        groups = get_texture_groups_list(yyp_data)
        return {
            "ok": True,
            "yyp": yyp_path.name,
            "configs": configs,
            "count": len(groups),
            **_dense_texture_groups(groups),
        }

    @mcp.tool()
    def gm_texture_group_read(
        name: str,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Read a texture group entry from the .yyp."""
        _ = ctx
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.project import find_texture_group, load_project_yyp

        yyp_path, yyp_data = load_project_yyp(project_directory, for_writing=False)
        hit = find_texture_group(yyp_data, name)
        if hit is None:
            return {
                "ok": False,
                "project_directory": str(project_directory),
                "yyp": yyp_path.name,
                "error": f"Texture group '{name}' not found",
            }
        _, tg = hit
        return {
            "ok": True,
            "project_directory": str(project_directory),
            "yyp": yyp_path.name,
            "texture_group": copy.deepcopy(tg),
        }

    @mcp.tool()
    def gm_texture_group_members(
        group_name: str,
        asset_types: Optional[List[str]] = None,
        configs: Optional[List[str]] = None,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        List members of a texture group (top-level and ConfigValues overrides).

        `members` lists each combination of top-level `group` and per-config `configs` once, with
        `assets` mapping a folder to asset names whose files are <folder>/<name>/<name>.yy.
        """
        _ = ctx
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.dense import assets_by_settings
        from gms_helpers.texture_group.scan import texture_group_members

        result = texture_group_members(project_directory, group_name, asset_types=asset_types, configs=configs)
        result["members"] = assets_by_settings(result.get("members", []), _group_settings)
        if not result.get("warnings"):
            result.pop("warnings", None)
        return result

    @mcp.tool()
    def gm_texture_group_scan(
        asset_types: Optional[List[str]] = None,
        configs: Optional[List[str]] = None,
        include_assets: bool = False,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        Scan a project for texture group health issues (missing groups, mismatches).

        Asset lists name each combination of top-level `group`, per-config `configs` (and, for a
        missing group, `where` it is named) once, with `assets` mapping a folder to asset names
        whose files are <folder>/<name>/<name>.yy. include_assets adds every asset that way.
        """
        _ = ctx
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.dense import assets_by_settings
        from gms_helpers.texture_group.scan import texture_group_scan

        result = texture_group_scan(
            project_directory,
            asset_types=asset_types,
            configs=configs,
            include_assets=include_assets,
        )
        result["missing_groups_referenced"] = {
            group: assets_by_settings(rows, lambda row: {"where": row.get("where")})
            for group, rows in (result.get("missing_groups_referenced") or {}).items()
        }
        result["mismatched_assets"] = assets_by_settings(result.get("mismatched_assets") or [], _group_settings)
        if include_assets:
            result["assets"] = assets_by_settings(result.get("assets") or [], _group_settings)
        else:
            result.pop("assets", None)
        return result

    # -----------------------------
    # Destructive tools (dry-run aware)
    # -----------------------------

    @mcp.tool()
    def gm_texture_group_create(
        name: str,
        template: str = "Default",
        patch: Optional[Dict[str, Any]] = None,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new texture group by cloning an existing template group (previews by default; pass dry_run=false to write)."""
        _ = ctx
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.mutations import texture_group_create
        from gms_helpers.texture_group.project import load_project_yyp

        yyp_path, _ = load_project_yyp(project_directory, for_writing=False)
        result = texture_group_create(project_directory, name, template=template, patch=patch, dry_run=dry_run)
        result.setdefault("project_directory", str(project_directory))
        result.setdefault("yyp", yyp_path.name)
        return result

    @mcp.tool()
    def gm_texture_group_update(
        name: str,
        patch: Dict[str, Any],
        configs: Optional[List[str]] = None,
        update_existing_configs: bool = True,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Update an existing texture group entry (previews by default; pass dry_run=false to write)."""
        _ = ctx
        if not dry_run and _requires_dry_run_for_tool("gm_texture_group_update"):
            return _dry_run_policy_blocked_result(
                "gm_texture_group_update",
                "Use dry_run=true, add gm_texture_group_update to GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST, or unset GMS_MCP_REQUIRE_DRY_RUN for this session.",
            )
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.mutations import texture_group_update
        from gms_helpers.texture_group.project import load_project_yyp

        yyp_path, _ = load_project_yyp(project_directory, for_writing=False)
        result = texture_group_update(
            project_directory,
            name,
            patch=patch,
            configs=configs,
            update_existing_configs=update_existing_configs,
            dry_run=dry_run,
        )
        result.setdefault("project_directory", str(project_directory))
        result.setdefault("yyp", yyp_path.name)
        return result

    @mcp.tool()
    def gm_texture_group_rename(
        old_name: str,
        new_name: str,
        update_references: bool = True,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Rename a texture group and (optionally) rewrite asset references (previews by default; pass dry_run=false to write)."""
        _ = ctx
        if not dry_run and _requires_dry_run_for_tool("gm_texture_group_rename"):
            return _dry_run_policy_blocked_result(
                "gm_texture_group_rename",
                "Use dry_run=true, add gm_texture_group_rename to GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST, or unset GMS_MCP_REQUIRE_DRY_RUN for this session.",
            )
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.mutations import texture_group_rename
        from gms_helpers.texture_group.project import load_project_yyp

        yyp_path, _ = load_project_yyp(project_directory, for_writing=False)
        result = texture_group_rename(
            project_directory,
            old_name,
            new_name,
            update_references=update_references,
            dry_run=dry_run,
        )
        result.setdefault("project_directory", str(project_directory))
        result.setdefault("yyp", yyp_path.name)
        return result

    @mcp.tool()
    def gm_texture_group_delete(
        name: str,
        reassign_to: Optional[str] = None,
        dry_run: bool = True,
        project_root: str = ".",
        resolution: TextureGroupDeleteResolution = None,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Delete a texture group (previews by default; pass dry_run=false to write). Blocks if referenced unless reassign_to is provided."""
        _ = ctx
        if resolution.action == "cancel":
            return {
                "ok": False,
                "cancelled": True,
                "message": "Texture-group deletion cancelled; no changes were made.",
            }
        if resolution.action == "reassign":
            reassign_to = resolution.reassign_to
        elif resolution.action == "delete":
            reassign_to = None
        if not dry_run and _requires_dry_run_for_tool("gm_texture_group_delete"):
            return _dry_run_policy_blocked_result(
                "gm_texture_group_delete",
                "Use dry_run=true, add gm_texture_group_delete to GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST, or unset GMS_MCP_REQUIRE_DRY_RUN for this session.",
            )
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.mutations import texture_group_delete
        from gms_helpers.texture_group.project import load_project_yyp

        yyp_path, _ = load_project_yyp(project_directory, for_writing=False)
        result = texture_group_delete(project_directory, name, reassign_to=reassign_to, dry_run=dry_run)
        result.setdefault("project_directory", str(project_directory))
        result.setdefault("yyp", yyp_path.name)
        return result

    @mcp.tool()
    def gm_texture_group_assign(
        group_name: str,
        asset_identifiers: Optional[List[str]] = None,
        asset_type: Optional[str] = None,
        name_contains: Optional[str] = None,
        folder_prefix: Optional[str] = None,
        from_group: Optional[str] = None,
        configs: Optional[List[str]] = None,
        include_top_level: bool = True,
        update_existing_configs: bool = True,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Assign assets to a texture group (previews by default; pass dry_run=false to write)."""
        _ = ctx
        if not dry_run and _requires_dry_run_for_tool("gm_texture_group_assign"):
            return _dry_run_policy_blocked_result(
                "gm_texture_group_assign",
                "Use dry_run=true, add gm_texture_group_assign to GMS_MCP_REQUIRE_DRY_RUN_ALLOWLIST, or unset GMS_MCP_REQUIRE_DRY_RUN for this session.",
            )
        project_directory = _resolve_project_directory(project_root)
        from gms_helpers.texture_group.mutations import texture_group_assign
        from gms_helpers.texture_group.project import load_project_yyp

        yyp_path, _ = load_project_yyp(project_directory, for_writing=False)
        result = texture_group_assign(
            project_directory,
            group_name,
            asset_identifiers=asset_identifiers,
            asset_type=asset_type,
            name_contains=name_contains,
            folder_prefix=folder_prefix,
            from_group=from_group,
            configs=configs,
            include_top_level=include_top_level,
            update_existing_configs=update_existing_configs,
            dry_run=dry_run,
        )
        result.setdefault("project_directory", str(project_directory))
        result.setdefault("yyp", yyp_path.name)
        return result
