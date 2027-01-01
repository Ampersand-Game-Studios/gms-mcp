from __future__ import annotations

import argparse
from typing import Annotated, Any, Dict

from pydantic import Field

from mcp.server.mcpserver import Resolve

from ..debug import _dbg
from ..dispatch import _run_with_fallback
from ..mcp_types import Context
from ..project import ProjectAccessError, _ensure_cli_on_sys_path, _resolve_repo_root
from ..resolution import ResolutionRuntime
from ..tool_types import OutputMode

# Per-tool name-collision resolvers; register() replaces each with its Resolve annotation.
CreateScriptResolution = Any
CreateObjectResolution = Any
CreateSpriteResolution = Any
CreateRoomResolution = Any
CreateFolderResolution = Any
CreateFontResolution = Any
CreateShaderResolution = Any
CreateAnimCurveResolution = Any
CreateSoundResolution = Any
CreatePathResolution = Any
CreateTilesetResolution = Any
CreateTimelineResolution = Any
CreateSequenceResolution = Any
CreateNoteResolution = Any


def register(mcp: Any, ContextType: Any, resolution_runtime: ResolutionRuntime) -> None:
    from .visual import register_sprites

    register_sprites(mcp, ContextType)
    globals()["Context"] = ContextType
    from ..resolution import NameCollisionDecision

    globals()["NameCollisionDecision"] = NameCollisionDecision

    def asset_name_resolution(tool_name: str) -> Any:
        resolver = resolution_runtime.asset_name_collision_resolver(tool_name)

        async def resolve_asset_name(ctx: Context, name: str, project_root: str = "."):
            try:
                return await resolver(name, project_root, ctx)
            except ProjectAccessError:
                return None

        return Annotated[NameCollisionDecision, Resolve(resolve_asset_name)]

    def resolved_asset_name(name: str, resolution: NameCollisionDecision | None) -> str:
        if resolution is None:
            return name
        if resolution.action == "rename" and resolution.replacement_name:
            return resolution.replacement_name
        return ""

    # One resolver per tool, so each applies that tool's own boundary checks.
    for kind, alias_name in {
        "script": "CreateScriptResolution",
        "object": "CreateObjectResolution",
        "sprite": "CreateSpriteResolution",
        "room": "CreateRoomResolution",
        "folder": "CreateFolderResolution",
        "font": "CreateFontResolution",
        "shader": "CreateShaderResolution",
        "animcurve": "CreateAnimCurveResolution",
        "sound": "CreateSoundResolution",
        "path": "CreatePathResolution",
        "tileset": "CreateTilesetResolution",
        "timeline": "CreateTimelineResolution",
        "sequence": "CreateSequenceResolution",
        "note": "CreateNoteResolution",
    }.items():
        globals()[alias_name] = asset_name_resolution(f"gm_create_{kind}")

    # -----------------------------
    # Asset creation tools
    # -----------------------------
    @mcp.tool()
    async def gm_create_script(
        name: str,
        resolution: CreateScriptResolution = None,
        parent_path: str = "",
        code: Annotated[
            str,
            Field(
                description=(
                    "The script's GML source, written to its .gml file. Without it a stub function "
                    "named after the script is created for you to replace."
                )
            ),
        ] = "",
        is_constructor: bool = False,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker script asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        # region agent log
        _dbg(
            "H2",
            "src/gms_mcp/gamemaker_mcp_server.py:gm_create_script:entry",
            "gm_create_script tool entry",
            {
                "name": name,
                "parent_path": parent_path,
                "project_root": project_root,
                "prefer_cli": prefer_cli,
                "skip_maintenance": skip_maintenance,
            },
        )
        # endregion
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="script",
            name=name,
            parent_path=parent_path,
            constructor=is_constructor,
            code=code or None,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "script",
            "--parent-path",
            parent_path,
        ]
        if is_constructor:
            cli_args.append("--constructor")
        if code:
            # One argument, so code that starts with "-" is never read as an option.
            cli_args.append(f"--code={code}")
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_object(
        name: str,
        resolution: CreateObjectResolution = None,
        parent_path: str = "",
        sprite_id: str = "",
        parent_object: str = "",
        create_code: Annotated[
            str,
            Field(
                description=(
                    "GML for the object's Create event. Every new object gets a Create event; without "
                    "this it holds a placeholder that gm_event_add can fill in later."
                )
            ),
        ] = "",
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker object asset, with its Create event, and register it in the project.

        `parent_path` is an existing folder such as "folders/Objects.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten. Add other
        events with gm_event_add and place the object in a room with gm_room_instance_add.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="object",
            name=name,
            parent_path=parent_path,
            sprite_id=sprite_id or None,
            parent_object=parent_object or None,
            create_code=create_code or None,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "object",
            "--parent-path",
            parent_path,
        ]
        if sprite_id:
            cli_args.extend(["--sprite-id", sprite_id])
        if parent_object:
            cli_args.extend(["--parent-object", parent_object])
        if create_code:
            cli_args.append(f"--create-code={create_code}")
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_sprite(
        name: str,
        resolution: CreateSpriteResolution = None,
        parent_path: str = "",
        frame_count: int = 1,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a GameMaker sprite asset with optional multi-frame support.

        Args:
            name: Sprite asset name (e.g., spr_player)
            parent_path: Existing parent folder path; omit to reuse or create the default Sprites folder
            frame_count: Number of animation frames (default: 1)
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="sprite",
            name=name,
            parent_path=parent_path,
            frame_count=frame_count,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "sprite",
            "--parent-path",
            parent_path,
            "--frame-count",
            str(frame_count),
        ]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_room(
        name: str,
        resolution: CreateRoomResolution = None,
        parent_path: str = "",
        width: int = 1024,
        height: int = 768,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker room asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="room",
            name=name,
            parent_path=parent_path,
            width=width,
            height=height,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "room",
            "--parent-path",
            parent_path,
            "--width",
            str(width),
            "--height",
            str(height),
        ]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_folder(
        name: str,
        path: Annotated[
            str,
            Field(
                description=(
                    'The folder\'s own path, such as "folders/UI/Menus.yy". Optional: without it the folder '
                    "goes in parent_path, or at the top level."
                )
            ),
        ] = "",
        parent_path: Annotated[
            str, Field(description='An existing folder to create it in, such as "folders/UI.yy".')
        ] = "",
        resolution: CreateFolderResolution = None,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a GameMaker asset-browser folder (`folders/My Folder.yy`), and any enclosing folders it needs.

        A name with slashes ("UI/Menus") nests the folder. Use the returned path as parent_path when
        creating assets inside it.
        """
        from gms_helpers.asset_types.project import folder_request

        requested_name, path = folder_request(name, path, parent_path)
        name = resolved_asset_name(requested_name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        if name != requested_name:
            path = f"{path.rsplit('/', 1)[0]}/{name}.yy"
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="folder",
            name=name,
            path=path,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "folder",
            "--path",
            path,
        ]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_font(
        name: str,
        resolution: CreateFontResolution = None,
        parent_path: str = "",
        font_name: str = "Arial",
        size: int = 12,
        bold: bool = False,
        italic: bool = False,
        aa_level: int = 1,
        uses_sdf: bool = True,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker font asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="font",
            name=name,
            parent_path=parent_path,
            font_name=font_name,
            size=size,
            bold=bold,
            italic=italic,
            aa_level=aa_level,
            uses_sdf=uses_sdf,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )

        cli_args = [
            "asset",
            "create",
            "font",
            "--parent-path",
            parent_path,
            "--font-name",
            font_name,
            "--size",
            str(size),
            "--aa-level",
            str(aa_level),
        ]
        if bold:
            cli_args.append("--bold")
        if italic:
            cli_args.append("--italic")
        cli_args.extend(["--uses-sdf" if uses_sdf else "--no-uses-sdf"])
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_shader(
        name: str,
        resolution: CreateShaderResolution = None,
        parent_path: str = "",
        shader_type: int = 1,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker shader asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="shader",
            name=name,
            parent_path=parent_path,
            shader_type=shader_type,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = ["asset", "create", "shader", "--parent-path", parent_path, "--shader-type", str(shader_type)]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_animcurve(
        name: str,
        resolution: CreateAnimCurveResolution = None,
        parent_path: str = "",
        curve_type: str = "linear",
        channel_name: str = "curve",
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create an new GameMaker animation curve asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="animcurve",
            name=name,
            parent_path=parent_path,
            curve_type=curve_type,
            channel_name=channel_name,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "animcurve",
            "--parent-path",
            parent_path,
            "--curve-type",
            curve_type,
            "--channel-name",
            channel_name,
        ]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_sound(
        name: str,
        resolution: CreateSoundResolution = None,
        parent_path: str = "",
        volume: float = 1.0,
        pitch: float = 1.0,
        sound_type: int = 0,
        bitrate: int = 128,
        sample_rate: int = 44100,
        format: int = 2,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker sound asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="sound",
            name=name,
            parent_path=parent_path,
            volume=volume,
            pitch=pitch,
            sound_type=sound_type,
            bitrate=bitrate,
            sample_rate=sample_rate,
            format=format,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "sound",
            "--parent-path",
            parent_path,
            "--volume",
            str(volume),
            "--pitch",
            str(pitch),
            "--sound-type",
            str(sound_type),
            "--bitrate",
            str(bitrate),
            "--sample-rate",
            str(sample_rate),
            "--format",
            str(format),
        ]
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_path(
        name: str,
        resolution: CreatePathResolution = None,
        parent_path: str = "",
        closed: bool = False,
        precision: int = 4,
        path_type: str = "straight",
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker path asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="path",
            name=name,
            parent_path=parent_path,
            closed=closed,
            precision=precision,
            path_type=path_type,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "path",
            "--parent-path",
            parent_path,
            "--precision",
            str(precision),
            "--path-type",
            path_type,
        ]
        if closed:
            cli_args.append("--closed")
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_tileset(
        name: str,
        resolution: CreateTilesetResolution = None,
        parent_path: str = "",
        sprite_id: str = "",
        tile_width: int = 32,
        tile_height: int = 32,
        tile_xsep: int = 0,
        tile_ysep: int = 0,
        tile_xoff: int = 0,
        tile_yoff: int = 0,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker tileset asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="tileset",
            name=name,
            parent_path=parent_path,
            sprite_id=sprite_id or None,
            tile_width=tile_width,
            tile_height=tile_height,
            tile_xsep=tile_xsep,
            tile_ysep=tile_ysep,
            tile_xoff=tile_xoff,
            tile_yoff=tile_yoff,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = [
            "asset",
            "create",
            "tileset",
            "--parent-path",
            parent_path,
            "--tile-width",
            str(tile_width),
            "--tile-height",
            str(tile_height),
            "--tile-xsep",
            str(tile_xsep),
            "--tile-ysep",
            str(tile_ysep),
            "--tile-xoff",
            str(tile_xoff),
            "--tile-yoff",
            str(tile_yoff),
        ]
        if sprite_id:
            cli_args.extend(["--sprite-id", sprite_id])
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_timeline(
        name: str,
        resolution: CreateTimelineResolution = None,
        parent_path: str = "",
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker timeline asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="timeline",
            name=name,
            parent_path=parent_path,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = ["asset", "create", "timeline"]
        if parent_path:
            cli_args.extend(["--parent-path", parent_path])
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_sequence(
        name: str,
        resolution: CreateSequenceResolution = None,
        parent_path: str = "",
        length: float = 60.0,
        playback_speed: float = 30.0,
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker sequence asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="sequence",
            name=name,
            parent_path=parent_path,
            length=length,
            playback_speed=playback_speed,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = ["asset", "create", "sequence"]
        if parent_path:
            cli_args.extend(["--parent-path", parent_path])
        cli_args.extend(["--length", str(length), "--playback-speed", str(playback_speed)])
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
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
    async def gm_create_note(
        name: str,
        resolution: CreateNoteResolution = None,
        parent_path: str = "",
        content: str = "",
        skip_maintenance: bool = True,
        no_auto_fix: bool = False,
        maintenance_verbose: bool = False,
        project_root: str = ".",
        prefer_cli: bool = False,
        output_mode: OutputMode = "full",
        tail_lines: int = 120,
        quiet: bool = False,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """Create a new GameMaker note asset and register it in the project (.yyp).

        `parent_path` is an existing folder such as "folders/Scripts.yy"; omit it to reuse or create
        the default folder for this asset type. An existing asset is never overwritten.
        """
        name = resolved_asset_name(name, resolution)
        if not name:
            return {
                "ok": False,
                "cancelled": resolution is not None and resolution.action == "cancel",
                "message": "A replacement name is required; existing assets are never overwritten.",
            }
        repo_root = _resolve_repo_root(project_root)
        _ensure_cli_on_sys_path(repo_root)
        from gms_helpers.commands.asset_commands import handle_asset_create

        args = argparse.Namespace(
            asset_type="note",
            name=name,
            parent_path=parent_path,
            content=content if content else None,
            skip_maintenance=skip_maintenance,
            no_auto_fix=no_auto_fix,
            maintenance_verbose=maintenance_verbose,
            project_root=project_root,
        )
        cli_args = ["asset", "create", "note"]
        if parent_path:
            cli_args.extend(["--parent-path", parent_path])
        if content:
            cli_args.extend(["--content", content])
        if skip_maintenance:
            cli_args.append("--skip-maintenance")
        if no_auto_fix:
            cli_args.append("--no-auto-fix")
        cli_args.extend(["--maintenance-verbose" if maintenance_verbose else "--no-maintenance-verbose"])
        cli_args.extend(["--", name])

        return await _run_with_fallback(
            direct_handler=handle_asset_create,
            direct_args=args,
            cli_args=cli_args,
            project_root=project_root,
            prefer_cli=prefer_cli,
            output_mode=output_mode,
            tail_lines=tail_lines,
            quiet=quiet,
            ctx=ctx,
        )
