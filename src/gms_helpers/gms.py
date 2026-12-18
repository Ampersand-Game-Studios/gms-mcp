#!/usr/bin/env python3
"""
GameMaker Studio Master CLI
Unified interface for all GameMaker development tools.
"""

import argparse
import contextlib
import io
import os
import platform
import sys
import time
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path

from gms_mcp.star_cta import HELP_EPILOG
from gms_mcp.telemetry import (
    cli_telemetry_suppressed,
    classify_error_family,
    classify_returned_failure,
    extract_cli_override,
    maybe_start_background_flush,
    queue_event,
    resolve_state,
    should_prompt_for_consent,
    prompt_for_consent,
)

# Import utilities for directory validation
from .cli_output import (
    CLI_JSON_SCHEMA_VERSION,
    build_cli_exception_envelope,
    build_cli_json_envelope,
    emit_cli_json,
)
from .utils import find_yyp, resolve_project_directory
from .exceptions import GMSError
from .operation_policy import (
    is_project_mutation,
    is_write_free_operation,
    operation_succeeded,
    read_only_mode_enabled,
    validate_project_operation,
)


def _default_runner_platform() -> str:
    """Choose a platform default that matches the host OS."""
    system = platform.system()
    if system == "Darwin":
        return "macOS"
    if system == "Linux":
        return "Linux"
    return "Windows"


def create_parser():
    """Create the master argument parser with all subcommands."""
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="gms",
        description="GameMaker Studio Development Tools",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  gms asset create script my_function
  gms event add o_player create
  gms workflow duplicate scripts/old.yy new_script
  gms room layer add r_level background my_bg
  gms maintenance auto --fix --verbose
  gms --json room instance list r_level    # Stable JSON output (schema v1.0)
  gms run start --output-location temp     # Use IDE-style temp directory (default)
  gms run start --output-location project  # Use classic output folder in project

{help_epilog}
        """.format(help_epilog=HELP_EPILOG),
    )

    # Global options
    parser.add_argument("--version", action="version", version=f"gms {_installed_package_version()}")
    parser.add_argument(
        "--project-root",
        default=".",
        help="Project root directory (directory containing .yyp, or repo root containing gamemaker/)",
    )
    parser.add_argument(
        "--telemetry",
        choices=["inherit", "on", "off"],
        default="inherit",
        help="Telemetry override for this run (default: inherit)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help=f"Emit stable machine-readable JSON output (schema v{CLI_JSON_SCHEMA_VERSION})",
    )

    # Create subcommand parsers
    subparsers = parser.add_subparsers(dest="category", help="Tool categories")
    subparsers.required = True

    # Add subcommand groups
    setup_asset_commands(subparsers)
    setup_event_commands(subparsers)
    setup_workflow_commands(subparsers)
    setup_texture_group_commands(subparsers)
    setup_sprite_commands(subparsers)
    setup_room_commands(subparsers)
    setup_maintenance_commands(subparsers)
    setup_runner_commands(subparsers)
    setup_diagnostics_commands(subparsers)
    setup_symbol_commands(subparsers)
    setup_skills_commands(subparsers)
    setup_telemetry_commands(subparsers)
    setup_upgrade_commands(subparsers)
    setup_doc_commands(subparsers)

    def disable_abbreviation(current):
        current.allow_abbrev = False
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    disable_abbreviation(child)

    disable_abbreviation(parser)
    return parser


def setup_skills_commands(subparsers):
    """Set up skills management commands."""
    skills_parser = subparsers.add_parser("skills", help="Manage Claude/OpenClaw skills for gms-mcp")
    skills_subparsers = skills_parser.add_subparsers(dest="skills_action", help="Skills actions")
    skills_subparsers.required = True

    # Install command
    install_parser = skills_subparsers.add_parser(
        "install", help="Install skills to Claude (default) or OpenClaw directories"
    )
    install_parser.add_argument(
        "--project",
        action="store_true",
        help="Install to workspace scope (./.claude or ./skills for OpenClaw) instead of home scope",
    )
    install_parser.add_argument(
        "--openclaw",
        action="store_true",
        help="Install to OpenClaw skills directories (./skills for --project, ~/.openclaw/skills for user scope)",
    )
    install_parser.add_argument("--force", action="store_true", help="Overwrite existing skill files")
    install_parser.set_defaults(func=handle_skills_install)

    # List command
    list_parser = skills_subparsers.add_parser("list", help="List available and installed skills")
    list_parser.add_argument(
        "--openclaw", action="store_true", help="Inspect OpenClaw skills directories instead of Claude directories"
    )
    list_parser.add_argument("--installed", action="store_true", help="Only show installed skills")
    list_parser.set_defaults(func=handle_skills_list)

    # Uninstall command
    uninstall_parser = skills_subparsers.add_parser("uninstall", help="Remove installed skills")
    uninstall_parser.add_argument(
        "--project",
        action="store_true",
        help="Remove from workspace scope (./.claude or ./skills for OpenClaw) instead of home scope",
    )
    uninstall_parser.add_argument(
        "--openclaw",
        action="store_true",
        help="Remove from OpenClaw skills directories (./skills for --project, ~/.openclaw/skills for user scope)",
    )
    uninstall_parser.set_defaults(func=handle_skills_uninstall)


def setup_telemetry_commands(subparsers):
    """Set up telemetry control commands."""
    telemetry_parser = subparsers.add_parser("telemetry", help="Manage local telemetry consent and queued events")
    telemetry_subparsers = telemetry_parser.add_subparsers(dest="telemetry_action", help="Telemetry actions")
    telemetry_subparsers.required = True

    enable_parser = telemetry_subparsers.add_parser("enable", help="Enable anonymous telemetry")
    enable_parser.add_argument(
        "--with-install-id", action="store_true", help="Also include a stable hashed install identifier"
    )
    enable_parser.set_defaults(func=handle_telemetry_enable)

    disable_parser = telemetry_subparsers.add_parser("disable", help="Disable anonymous telemetry")
    disable_parser.set_defaults(func=handle_telemetry_disable)

    status_parser = telemetry_subparsers.add_parser("status", help="Show telemetry status")
    status_parser.set_defaults(func=handle_telemetry_status)

    flush_parser = telemetry_subparsers.add_parser("flush", help="Upload queued telemetry immediately")
    flush_parser.set_defaults(func=handle_telemetry_flush)

    clear_parser = telemetry_subparsers.add_parser("clear", help="Delete queued local telemetry")
    clear_parser.set_defaults(func=handle_telemetry_clear)


def handle_upgrade(args: argparse.Namespace) -> dict:
    from gms_mcp.upgrade import run_upgrade

    result = run_upgrade(
        check_only=bool(getattr(args, "check", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        force=bool(getattr(args, "force", False)),
    )
    if not getattr(args, "json_output", False):
        stream = sys.stdout if result.get("ok") else sys.stderr
        print(result.get("message", ""), file=stream)
    return result


def setup_upgrade_commands(subparsers):
    """Set up the one-command package upgrade command."""
    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="Upgrade gms-mcp using the active environment's package manager",
    )
    upgrade_parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether a newer version is available without upgrading",
    )
    upgrade_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the detected install method and upgrade command without running it",
    )
    upgrade_parser.add_argument(
        "--force",
        action="store_true",
        help="Run the upgrade command even if already on the latest version or editable install",
    )
    upgrade_parser.set_defaults(func=handle_upgrade)


def setup_doc_commands(subparsers):
    """Set up GML documentation commands."""
    doc_parser = subparsers.add_parser("doc", help="GML documentation lookup and search")
    doc_subparsers = doc_parser.add_subparsers(dest="doc_action", help="Documentation actions")
    doc_subparsers.required = True

    # Lookup command
    lookup_parser = doc_subparsers.add_parser("lookup", help="Look up a specific GML function")
    lookup_parser.add_argument("function_name", help="Name of the GML function (e.g., draw_sprite)")
    lookup_parser.add_argument("--refresh", action="store_true", help="Bypass cache and fetch fresh documentation")
    lookup_parser.set_defaults(func=handle_doc_lookup)

    # Search command
    search_parser = doc_subparsers.add_parser("search", help="Search for GML functions")
    search_parser.add_argument("query", help="Search query")
    search_parser.add_argument("--category", dest="doc_category", help="Filter by category (e.g., Drawing, Strings)")
    search_parser.add_argument("--limit", type=int, default=20, help="Maximum results (default: 20)")
    search_parser.set_defaults(func=handle_doc_search)

    # List command
    list_parser = doc_subparsers.add_parser("list", help="List GML functions")
    list_parser.add_argument("--category", dest="doc_category", help="Filter by category")
    list_parser.add_argument("--pattern", help="Filter by regex pattern")
    list_parser.add_argument("--limit", type=int, default=100, help="Maximum results (default: 100)")
    list_parser.set_defaults(func=handle_doc_list)

    # Categories command
    categories_parser = doc_subparsers.add_parser("categories", help="List all GML categories")
    categories_parser.set_defaults(func=handle_doc_categories)

    # Cache subcommands
    cache_parser = doc_subparsers.add_parser("cache", help="Manage documentation cache")
    cache_subparsers = cache_parser.add_subparsers(dest="cache_action", help="Cache actions")
    cache_subparsers.required = True

    # Cache stats
    stats_parser = cache_subparsers.add_parser("stats", help="Show cache statistics")
    stats_parser.set_defaults(func=handle_doc_cache_stats)

    # Cache clear
    clear_parser = cache_subparsers.add_parser("clear", help="Clear the documentation cache")
    clear_parser.add_argument(
        "--functions-only", action="store_true", help="Only clear cached functions, keep the index"
    )
    clear_parser.set_defaults(func=handle_doc_cache_clear)


def setup_diagnostics_commands(subparsers):
    """Set up diagnostics commands."""
    parser = subparsers.add_parser("diagnostics", help="Run project diagnostics")
    parser.add_argument("--depth", default="quick", choices=["quick", "deep"], help="Search depth (default: quick)")
    parser.add_argument("--include-info", action="store_true", help="Include info-level diagnostics")
    parser.set_defaults(func=handle_diagnostics)


def setup_asset_commands(subparsers):
    """Set up asset management commands."""
    asset_parser = subparsers.add_parser("asset", help="Create and manage assets")
    asset_subparsers = asset_parser.add_subparsers(dest="asset_action", help="Asset actions")
    asset_subparsers.required = True

    # Asset creation
    create_parser = asset_subparsers.add_parser("create", help="Create new assets")
    create_subparsers = create_parser.add_subparsers(dest="asset_type", help="Asset type to create")
    create_subparsers.required = True

    # Add all asset type parsers
    setup_script_parser(create_subparsers)
    setup_object_parser(create_subparsers)
    setup_sprite_parser(create_subparsers)
    setup_room_parser(create_subparsers)
    setup_folder_parser(create_subparsers)
    setup_font_parser(create_subparsers)
    setup_shader_parser(create_subparsers)
    setup_animcurve_parser(create_subparsers)
    setup_sound_parser(create_subparsers)
    setup_path_parser(create_subparsers)
    setup_tileset_parser(create_subparsers)
    setup_timeline_parser(create_subparsers)
    setup_sequence_parser(create_subparsers)
    setup_note_parser(create_subparsers)

    # Asset deletion
    delete_parser = asset_subparsers.add_parser("delete", help="Delete assets")
    delete_parser.add_argument(
        "asset_type",
        choices=[
            "script",
            "object",
            "sprite",
            "room",
            "folder",
            "font",
            "shader",
            "animcurve",
            "sound",
            "path",
            "tileset",
            "timeline",
            "sequence",
            "note",
        ],
        help="Type of asset to delete",
    )
    delete_parser.add_argument("name", help="Name of asset to delete")
    delete_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be deleted without making changes"
    )
    delete_parser.set_defaults(func=handle_asset_delete)


def setup_script_parser(subparsers):
    """Set up script creation parser."""
    parser = subparsers.add_parser("script", help="Create a script asset")
    parser.add_argument("name", help="Script name (snake_case or PascalCase with --constructor)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Scripts.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument(
        "--constructor", action="store_true", help="Create a constructor script (allows PascalCase naming)"
    )
    parser.add_argument("--code", default=None, help="GML source for the script, written instead of the stub")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="script")


def setup_object_parser(subparsers):
    """Set up object creation parser."""
    parser = subparsers.add_parser("object", help="Create an object asset")
    parser.add_argument("name", help="Object name (o_ or obj_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Objects.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument("--sprite-id", help="Sprite resource ID")
    parser.add_argument("--parent-object", help="Parent object name (for inheritance)")
    parser.add_argument("--create-code", default=None, help="GML for the Create event, written instead of the stub")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="object")


def setup_sprite_parser(subparsers):
    """Set up sprite creation parser."""
    parser = subparsers.add_parser("sprite", help="Create a sprite asset")
    parser.add_argument("name", help="Sprite name (spr_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Sprites.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument("--frame-count", type=int, default=1, help="Number of animation frames (default: 1)")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="sprite")


def setup_room_parser(subparsers):
    """Set up room creation parser."""
    parser = subparsers.add_parser("room", help="Create a room asset")
    parser.add_argument("name", help="Room name (r_, rm_ or room_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Rooms.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument("--width", type=int, default=1024, help="Room width (default: 1024)")
    parser.add_argument("--height", type=int, default=768, help="Room height (default: 768)")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="room")


def setup_folder_parser(subparsers):
    """Set up folder creation parser."""
    parser = subparsers.add_parser("folder", help="Create a folder asset")
    parser.add_argument("name", help="Folder name")
    parser.add_argument(
        "--path", default="", help='The folder\'s own path (e.g., "folders/UI/My Folder.yy"); default: top level'
    )
    parser.add_argument("--parent-path", default="", help='Existing folder to create it in (e.g., "folders/UI.yy")')
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="folder")


def setup_font_parser(subparsers):
    """Set up font creation parser."""
    parser = subparsers.add_parser("font", help="Create a font asset")
    parser.add_argument("name", help="Font name (fnt_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Fonts.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument("--font-name", default="Arial", help="Font family name (default: Arial)")
    parser.add_argument("--size", type=int, default=12, help="Font size (default: 12)")
    parser.add_argument("--bold", action="store_true", help="Make font bold")
    parser.add_argument("--italic", action="store_true", help="Make font italic")
    parser.add_argument(
        "--aa-level", type=int, default=1, choices=[0, 1, 2, 3], help="Anti-aliasing level (0-3, default: 1)"
    )
    parser.add_argument(
        "--uses-sdf", action=argparse.BooleanOptionalAction, default=True, help="Use SDF rendering (default: True)"
    )
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="font")


def setup_shader_parser(subparsers):
    """Set up shader creation parser."""
    parser = subparsers.add_parser("shader", help="Create a shader asset")
    parser.add_argument("name", help="Shader name (sh_ or shader_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help='Optional parent folder path (e.g. "folders/Shaders.yy"). If omitted, an appropriate logical folder is reused or created.',
    )
    parser.add_argument(
        "--shader-type",
        type=int,
        default=1,
        choices=[1, 2, 3, 4],
        help="Shader type: 1=GLSL ES, 2=GLSL, 3=HLSL 9, 4=HLSL 11 (default: 1)",
    )
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="shader")


def setup_animcurve_parser(subparsers):
    """Set up animation curve creation parser."""
    parser = subparsers.add_parser("animcurve", help="Create an animation curve asset")
    parser.add_argument("name", help="Animation curve name (curve_ or ac_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument(
        "--curve-type",
        default="linear",
        choices=["linear", "smooth", "ease_in", "ease_out"],
        help="Curve type (default: linear)",
    )
    parser.add_argument("--channel-name", default="curve", help="Channel name (default: curve)")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="animcurve")


def setup_sound_parser(subparsers):
    """Set up sound creation parser."""
    parser = subparsers.add_parser("sound", help="Create a sound asset")
    parser.add_argument("name", help="Sound name (snd_ or sfx_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--volume", type=float, default=1.0, help="Volume (0.0-1.0, default: 1.0)")
    parser.add_argument("--pitch", type=float, default=1.0, help="Pitch (default: 1.0)")
    parser.add_argument(
        "--sound-type",
        type=int,
        default=0,
        choices=[0, 1, 2],
        help="Sound type: 0=Normal, 1=Background, 2=3D (default: 0)",
    )
    parser.add_argument("--bitrate", type=int, default=128, help="Bitrate (default: 128)")
    parser.add_argument("--sample-rate", type=int, default=44100, help="Sample rate (default: 44100)")
    parser.add_argument(
        "--format", type=int, default=2, choices=[0, 1, 2], help="Preferred format: 0=OGG, 1=MP3, 2=WAV (default: 2)"
    )
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="sound")


def setup_path_parser(subparsers):
    """Set up path creation parser."""
    parser = subparsers.add_parser("path", help="Create a path asset")
    parser.add_argument("name", help="Path name (pth_ or path_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--closed", action="store_true", help="Make path closed (loops back to start)")
    parser.add_argument("--precision", type=int, default=4, help="Path precision (default: 4)")
    parser.add_argument(
        "--path-type",
        default="straight",
        choices=["straight", "smooth", "circle"],
        help="Path type (default: straight)",
    )
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="path")


def setup_tileset_parser(subparsers):
    """Set up tileset creation parser."""
    parser = subparsers.add_parser("tileset", help="Create a tileset asset")
    parser.add_argument("name", help="Tileset name (ts_ or tile_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--sprite-id", help="Sprite resource ID to use for tiles")
    parser.add_argument("--tile-width", type=int, default=32, help="Tile width (default: 32)")
    parser.add_argument("--tile-height", type=int, default=32, help="Tile height (default: 32)")
    parser.add_argument("--tile-xsep", type=int, default=0, help="Horizontal separation (default: 0)")
    parser.add_argument("--tile-ysep", type=int, default=0, help="Vertical separation (default: 0)")
    parser.add_argument("--tile-xoff", type=int, default=0, help="Horizontal offset (default: 0)")
    parser.add_argument("--tile-yoff", type=int, default=0, help="Vertical offset (default: 0)")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="tileset")


def setup_timeline_parser(subparsers):
    """Set up timeline creation parser."""
    parser = subparsers.add_parser("timeline", help="Create a timeline asset")
    parser.add_argument("name", help="Timeline name (tl_ or timeline_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="timeline")


def setup_sequence_parser(subparsers):
    """Set up sequence creation parser."""
    parser = subparsers.add_parser("sequence", help="Create a sequence asset")
    parser.add_argument("name", help="Sequence name (seq_ or sequence_ prefix)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--length", type=float, default=60.0, help="Sequence length in frames (default: 60.0)")
    parser.add_argument("--playback-speed", type=float, default=30.0, help="Playback speed in FPS (default: 30.0)")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="sequence")


def setup_note_parser(subparsers):
    """Set up note creation parser."""
    parser = subparsers.add_parser("note", help="Create a note asset")
    parser.add_argument("name", help="Note name (letters, numbers, underscores, hyphens, spaces)")
    parser.add_argument(
        "--parent-path",
        default="",
        help="Optional parent folder path. If omitted, an appropriate logical folder is reused or created.",
    )
    parser.add_argument("--content", help="Initial note content")
    parser.add_argument("--skip-maintenance", action="store_true", help="Skip pre/post validation")
    parser.add_argument("--no-auto-fix", action="store_true", help="Do not automatically fix issues")
    parser.add_argument(
        "--maintenance-verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Show verbose maintenance output",
    )
    parser.set_defaults(func=handle_asset_create, asset_type="note")


def setup_event_commands(subparsers):
    """Set up event management commands."""
    event_parser = subparsers.add_parser("event", help="Manage object events")
    event_subparsers = event_parser.add_subparsers(dest="event_action", help="Event actions")
    event_subparsers.required = True

    # Add command
    add_parser = event_subparsers.add_parser("add", help="Add an event to an object")
    add_parser.add_argument("object", help="Object name (e.g., o_player)")
    add_parser.add_argument("event", help="Event specification (e.g., create, step:1)")
    add_parser.add_argument("--template", help="Inline GML event content (not a file path)")
    add_parser.add_argument("--overwrite", action="store_true", help="Replace the code of an event that already exists")
    add_parser.set_defaults(func=handle_event_add)

    # Remove command
    remove_parser = event_subparsers.add_parser("remove", help="Remove an event from an object")
    remove_parser.add_argument("object", help="Object name (e.g., o_player)")
    remove_parser.add_argument("event", help="Event specification (e.g., create, step:1)")
    remove_parser.add_argument(
        "--keep-file",
        action="store_true",
        help="Keep the event code, renamed to <Event>.removed.gml so it is not an orphaned event file",
    )
    remove_parser.set_defaults(func=handle_event_remove)

    # Duplicate command
    dup_parser = event_subparsers.add_parser("duplicate", help="Duplicate an event within an object")
    dup_parser.add_argument("object", help="Object name (e.g., o_player)")
    dup_parser.add_argument("source_event", help="Source event specification (e.g., step:0)")
    dup_parser.add_argument("target_event", help="Target event specification (e.g., step:1 or collision:o_wall)")
    dup_parser.set_defaults(func=handle_event_duplicate)

    # List command
    list_parser = event_subparsers.add_parser("list", help="List all events for an object")
    list_parser.add_argument("object", help="Object name (e.g., o_player)")
    list_parser.set_defaults(func=handle_event_list)

    # Validate command
    validate_parser = event_subparsers.add_parser("validate", help="Validate object events")
    validate_parser.add_argument("object", help="Object name (e.g., o_player)")
    validate_parser.set_defaults(func=handle_event_validate)

    # Fix command
    fix_parser = event_subparsers.add_parser("fix", help="Fix object event issues")
    fix_parser.add_argument("object", help="Object name (e.g., o_player)")
    fix_parser.add_argument(
        "--no-safe-mode",
        dest="safe_mode",
        action="store_false",
        help="Allow potentially destructive fixes (add orphan events)",
    )
    fix_parser.set_defaults(func=handle_event_fix)


def setup_workflow_commands(subparsers):
    """Set up workflow commands."""
    workflow_parser = subparsers.add_parser("workflow", help="Asset workflow operations")
    workflow_subparsers = workflow_parser.add_subparsers(dest="workflow_action", help="Workflow actions")
    workflow_subparsers.required = True

    # Duplicate command
    dup_parser = workflow_subparsers.add_parser("duplicate", help="Duplicate an asset with new name")
    dup_parser.add_argument("asset_path", help="Asset .yy path relative to project root")
    dup_parser.add_argument("new_name", help="New asset name")
    dup_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompts")
    dup_parser.set_defaults(func=handle_workflow_duplicate)

    # Rename command
    rename_parser = workflow_subparsers.add_parser("rename", help="Rename an asset")
    rename_parser.add_argument("asset_path", help="Asset .yy path relative to project root")
    rename_parser.add_argument("new_name", help="New asset name")
    rename_parser.set_defaults(func=handle_workflow_rename)

    # Safe delete command
    safe_delete_parser = workflow_subparsers.add_parser("safe-delete", help="Dependency-aware asset deletion")
    safe_delete_parser.add_argument("--asset-type", required=True, help="Asset type (e.g., script, object, sprite)")
    safe_delete_parser.add_argument("--asset-name", required=True, help="Asset name (e.g., o_player)")
    safe_delete_parser.add_argument("--force", action="store_true", help="Allow delete when dependencies exist")
    safe_delete_parser.add_argument("--apply", action="store_true", help="Apply deletion (default is dry-run)")
    safe_delete_parser.set_defaults(func=handle_workflow_safe_delete)

    # Swap sprite command
    swap_parser = workflow_subparsers.add_parser("swap-sprite", help="Replace sprite's PNG source")
    swap_parser.add_argument("asset_path", help="Sprite .yy path relative to project root")
    swap_parser.add_argument("png", help="Path to replacement PNG file")
    swap_parser.add_argument("--frame", type=int, default=0, help="Frame index to replace (0-indexed, default: 0)")
    swap_parser.set_defaults(func=handle_workflow_swap_sprite)


def setup_texture_group_commands(subparsers):
    """Set up texture group commands."""
    tg_parser = subparsers.add_parser("texture-groups", help="Create, inspect, and edit texture groups")
    tg_subparsers = tg_parser.add_subparsers(dest="tg_action", help="Texture group actions")
    tg_subparsers.required = True

    # List
    list_parser = tg_subparsers.add_parser("list", help="List texture groups")
    list_parser.set_defaults(func=handle_texture_groups_list)

    # Show
    show_parser = tg_subparsers.add_parser("show", help="Show a texture group")
    show_parser.add_argument("name", help="Texture group name")
    show_parser.set_defaults(func=handle_texture_groups_show)

    # Create
    create_parser = tg_subparsers.add_parser("create", help="Create a texture group")
    create_parser.add_argument("name", help="Texture group name")
    create_parser.add_argument("--template", default="Default", help="Template group to clone (default: Default)")
    create_parser.add_argument("--set", action="append", help="Patch field key=value (repeatable)")
    create_parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    create_parser.set_defaults(func=handle_texture_groups_create)

    # Update
    update_parser = tg_subparsers.add_parser("update", help="Update a texture group")
    update_parser.add_argument("name", help="Texture group name")
    update_parser.add_argument("--set", action="append", help="Patch field key=value (repeatable)")
    update_parser.add_argument("--configs", help="Comma-separated config names to set (creates overrides)")
    update_parser.add_argument(
        "--update-existing-configs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Update existing ConfigValues entries (default: true)",
    )
    update_parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    update_parser.set_defaults(func=handle_texture_groups_update)

    # Rename
    rename_parser = tg_subparsers.add_parser("rename", help="Rename a texture group")
    rename_parser.add_argument("old_name", help="Existing texture group name")
    rename_parser.add_argument("new_name", help="New texture group name")
    rename_parser.add_argument(
        "--no-update-references",
        dest="update_references",
        action="store_false",
        help="Do not update asset references",
    )
    rename_parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    rename_parser.set_defaults(func=handle_texture_groups_rename)

    # Delete
    delete_parser = tg_subparsers.add_parser("delete", help="Delete a texture group")
    delete_parser.add_argument("name", help="Texture group name")
    delete_parser.add_argument("--reassign-to", dest="reassign_to", help="Texture group to reassign assets to")
    delete_parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    delete_parser.set_defaults(func=handle_texture_groups_delete)

    # Members
    members_parser = tg_subparsers.add_parser("members", help="List texture group members")
    members_parser.add_argument("group", help="Texture group name")
    members_parser.add_argument("--types", help="Comma-separated asset types (e.g., sprite,font,tileset)")
    members_parser.add_argument("--configs", help="Comma-separated config names to include")
    members_parser.set_defaults(func=handle_texture_groups_members)

    # Assign
    assign_parser = tg_subparsers.add_parser("assign", help="Assign assets to a texture group")
    assign_parser.add_argument("group", help="Texture group name")
    assign_parser.add_argument("--assets", help="Comma-separated asset identifiers (name or relative .yy path)")
    assign_parser.add_argument("--type", dest="asset_type", help="Asset type filter (e.g., sprite)")
    assign_parser.add_argument(
        "--name-contains", dest="name_contains", help="Filter by name substring (case-insensitive)"
    )
    assign_parser.add_argument(
        "--folder-prefix", dest="folder_prefix", help="Logical IDE folder prefix (e.g. folders/Sprites/UI)"
    )
    assign_parser.add_argument("--from-group", dest="from_group", help="Only assign assets currently in this group")
    assign_parser.add_argument("--configs", help="Comma-separated config names to set (creates overrides)")
    assign_parser.add_argument(
        "--no-top-level", dest="no_top_level", action="store_true", help="Do not change top-level textureGroupId"
    )
    assign_parser.add_argument(
        "--no-update-existing-configs",
        dest="no_update_existing_configs",
        action="store_true",
        help="Do not update existing ConfigValues entries",
    )
    assign_parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    assign_parser.set_defaults(func=handle_texture_groups_assign)


def setup_sprite_commands(subparsers):
    """Set up sprite frame manipulation commands."""
    sprite_cmd_parser = subparsers.add_parser("sprite-frames", help="Sprite frame manipulation")
    sprite_subparsers = sprite_cmd_parser.add_subparsers(dest="sprite_action", help="Sprite frame actions")
    sprite_subparsers.required = True

    # Add frame
    add_parser = sprite_subparsers.add_parser("add", help="Add a frame to a sprite")
    add_parser.add_argument("sprite_path", help="Sprite .yy path relative to project root")
    add_parser.add_argument("--position", type=int, default=-1, help="Insert position (-1 = append at end)")
    add_parser.add_argument("--source", help="Source PNG path (creates blank if omitted)")
    add_parser.set_defaults(func=handle_sprite_add_frame)

    # Remove frame
    remove_parser = sprite_subparsers.add_parser("remove", help="Remove a frame from a sprite")
    remove_parser.add_argument("sprite_path", help="Sprite .yy path relative to project root")
    remove_parser.add_argument("position", type=int, help="Frame position to remove (0-indexed)")
    remove_parser.set_defaults(func=handle_sprite_remove_frame)

    # Duplicate frame
    dup_parser = sprite_subparsers.add_parser("duplicate", help="Duplicate a frame within a sprite")
    dup_parser.add_argument("sprite_path", help="Sprite .yy path relative to project root")
    dup_parser.add_argument("source_position", type=int, help="Frame index to duplicate")
    dup_parser.add_argument("--target", type=int, default=-1, help="Target position (-1 = after source)")
    dup_parser.set_defaults(func=handle_sprite_duplicate_frame)

    # Import strip
    import_parser = sprite_subparsers.add_parser("import-strip", help="Import sprite strip/sheet as new sprite")
    import_parser.add_argument("name", help="Sprite name to create")
    import_parser.add_argument("source", help="Path to source PNG strip/sheet")
    import_parser.add_argument("--parent-path", default="", help="Parent folder path")
    import_parser.add_argument(
        "--layout",
        choices=["horizontal", "vertical", "grid"],
        default="horizontal",
        help="Strip layout (default: horizontal)",
    )
    import_parser.add_argument("--frame-width", type=int, help="Frame width in pixels")
    import_parser.add_argument("--frame-height", type=int, help="Frame height in pixels")
    import_parser.add_argument("--columns", type=int, help="Number of columns (for grid layout)")
    import_parser.add_argument(
        "--frame-count", type=int, help="Number of frames (a strip is divided into this many equal frames)"
    )
    import_parser.set_defaults(func=handle_sprite_import_strip)

    # Get frame count
    count_parser = sprite_subparsers.add_parser("count", help="Get frame count for a sprite")
    count_parser.add_argument("sprite_path", help="Sprite .yy path relative to project root")
    count_parser.set_defaults(func=handle_sprite_frame_count)


def setup_room_commands(subparsers):
    """Set up room management commands."""
    room_parser = subparsers.add_parser("room", help="Manage rooms, layers, and instances")
    room_subparsers = room_parser.add_subparsers(dest="room_category", help="Room management categories")
    room_subparsers.required = True

    # Standard room operations (duplicate, rename, delete, list)
    ops_parser = room_subparsers.add_parser("ops", help="Standard room operations")
    ops_subparsers = ops_parser.add_subparsers(dest="ops_action", help="Room operations")
    ops_subparsers.required = True

    # Duplicate room
    duplicate_parser = ops_subparsers.add_parser("duplicate", help="Duplicate an existing room")
    duplicate_parser.add_argument("source_room", help="Source room name (e.g., r_level_01)")
    duplicate_parser.add_argument("new_name", help="New room name (e.g., r_level_02)")
    duplicate_parser.set_defaults(func=handle_room_duplicate)

    # Rename room
    rename_parser = ops_subparsers.add_parser("rename", help="Rename an existing room")
    rename_parser.add_argument("room_name", help="Current room name (e.g., r_old_name)")
    rename_parser.add_argument("new_name", help="New room name (e.g., r_new_name)")
    rename_parser.set_defaults(func=handle_room_rename)

    # Delete room
    delete_parser = ops_subparsers.add_parser("delete", help="Delete a room")
    delete_parser.add_argument("room_name", help="Room name to delete (e.g., r_unused)")
    delete_parser.add_argument("--dry-run", action="store_true", help="Preview deletion without actually deleting")
    delete_parser.add_argument("--force", action="store_true", help="Delete despite current incoming references")
    delete_parser.set_defaults(func=handle_room_delete)

    # List rooms
    list_parser = ops_subparsers.add_parser("list", help="List all rooms in the project")
    list_parser.add_argument("--verbose", action="store_true", help="Show detailed room information")
    list_parser.set_defaults(func=handle_room_list)

    # Layer management
    layer_parser = room_subparsers.add_parser("layer", help="Manage room layers")
    layer_subparsers = layer_parser.add_subparsers(dest="layer_action", help="Layer actions")
    layer_subparsers.required = True

    # Add layer
    layer_add_parser = layer_subparsers.add_parser("add", help="Add a layer to a room")
    layer_add_parser.add_argument("room_name", help="Room name (e.g., r_level)")
    # Accept some common synonyms/casing to reduce foot-guns in MCP usage.
    layer_add_parser.add_argument(
        "layer_type",
        type=lambda s: (s or "").strip().lower(),
        choices=["background", "instance", "instances", "asset", "tile", "path", "effect"],
        help="Layer type",
    )
    layer_add_parser.add_argument("layer_name", help="Layer name")
    layer_add_parser.add_argument(
        "--depth", type=int, default=None, help="Layer depth (default: on top of the existing layers)"
    )
    layer_add_parser.add_argument("--tileset", help="Tileset name (required for tile layers)")
    layer_add_parser.set_defaults(func=handle_room_layer_add)

    # Remove layer
    layer_remove_parser = layer_subparsers.add_parser("remove", help="Remove a layer from a room")
    layer_remove_parser.add_argument("room_name", help="Room name")
    layer_remove_parser.add_argument("layer_name", help="Layer name to remove")
    layer_remove_parser.set_defaults(func=handle_room_layer_remove)

    # List layers
    layer_list_parser = layer_subparsers.add_parser("list", help="List all layers in a room")
    layer_list_parser.add_argument("room_name", help="Room name")
    layer_list_parser.set_defaults(func=handle_room_layer_list)

    # Instance management
    instance_parser = room_subparsers.add_parser("instance", help="Manage object instances in rooms")
    instance_subparsers = instance_parser.add_subparsers(dest="instance_action", help="Instance actions")
    instance_subparsers.required = True

    # Add instance
    instance_add_parser = instance_subparsers.add_parser("add", help="Add object instance to room")
    instance_add_parser.add_argument("room_name", help="Room name")
    instance_add_parser.add_argument("object_name", help="Object name (e.g., o_player)")
    instance_add_parser.add_argument("x", type=float, help="X position")
    instance_add_parser.add_argument("y", type=float, help="Y position")
    instance_add_parser.add_argument("--layer", help="Layer name to place instance on")
    instance_add_parser.set_defaults(func=handle_room_instance_add)

    # Remove instance
    instance_remove_parser = instance_subparsers.add_parser("remove", help="Remove object instance from room")
    instance_remove_parser.add_argument("room_name", help="Room name")
    instance_remove_parser.add_argument("instance_id", help="Instance ID to remove")
    instance_remove_parser.set_defaults(func=handle_room_instance_remove)

    # List instances
    instance_list_parser = instance_subparsers.add_parser("list", help="List all instances in room")
    instance_list_parser.add_argument("room_name", help="Room name")
    instance_list_parser.set_defaults(func=handle_room_instance_list)


def setup_maintenance_commands(subparsers):
    """Set up maintenance commands."""
    maint_parser = subparsers.add_parser("maintenance", help="Project maintenance and validation")
    maint_subparsers = maint_parser.add_subparsers(dest="maintenance_action", help="Maintenance actions")
    maint_subparsers.required = True

    # Auto maintenance
    auto_parser = maint_subparsers.add_parser("auto", help="Run comprehensive auto-maintenance")
    auto_parser.add_argument("--fix", action="store_true", help="Automatically fix issues")
    auto_parser.add_argument(
        "--verbose", action=argparse.BooleanOptionalAction, default=True, help="Show detailed output"
    )
    auto_parser.set_defaults(func=handle_maintenance_auto)

    # Lint
    lint_parser = maint_subparsers.add_parser("lint", help="Check project for JSON errors and naming issues")
    lint_parser.add_argument("--fix", action="store_true", help="Automatically fix issues where possible")
    lint_parser.set_defaults(func=handle_maintenance_lint)

    # Validate JSON
    validate_json_parser = maint_subparsers.add_parser("validate-json", help="Validate JSON syntax in project files")
    validate_json_parser.set_defaults(func=handle_maintenance_validate_json)

    # List orphans
    orphans_parser = maint_subparsers.add_parser("list-orphans", help="Find orphaned and missing assets")
    orphans_parser.set_defaults(func=handle_maintenance_list_orphans)

    # Prune missing
    prune_parser = maint_subparsers.add_parser(
        "prune-missing", help="Remove missing asset references from project file"
    )
    prune_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be removed without making changes"
    )
    prune_parser.set_defaults(func=handle_maintenance_prune_missing)

    # Validate paths
    validate_parser = maint_subparsers.add_parser(
        "validate-paths", help="Check that all folder paths referenced in assets exist"
    )
    validate_parser.add_argument(
        "--strict-disk-check", action="store_true", help="Also check that folder .yy files exist on disk"
    )
    validate_parser.add_argument(
        "--include-parent-folders",
        action="store_true",
        help="Show parent folders as orphaned even if they have subfolders with assets",
    )
    validate_parser.set_defaults(func=handle_maintenance_validate_paths)

    # Dedupe resources
    dedupe_parser = maint_subparsers.add_parser(
        "dedupe-resources", help="Remove duplicate resource entries from project file"
    )
    dedupe_parser.add_argument(
        "--auto", action="store_true", help="Automatically keep first occurrence of each duplicate"
    )
    dedupe_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be changed without making changes"
    )
    dedupe_parser.set_defaults(func=handle_maintenance_dedupe_resources)

    # Restore a trash batch
    restore_trash_parser = maint_subparsers.add_parser(
        "restore-trash", help="Move a maintenance trash batch back to its original paths"
    )
    restore_trash_parser.add_argument("trash_name", help="Trash batch folder name (see the cleanup result)")
    restore_trash_parser.set_defaults(func=handle_maintenance_restore_trash)

    # Normalize names
    normalize_parser = maint_subparsers.add_parser(
        "normalize-names",
        help="Plan or apply naming-convention asset renames",
    )
    normalize_parser.add_argument("--fix", action="store_true", help="Apply planned renames")
    normalize_parser.add_argument("--asset-type", help="Only normalize one asset type, such as room or object")
    normalize_parser.set_defaults(func=handle_maintenance_normalize_names)

    # Sync events
    sync_events_parser = maint_subparsers.add_parser("sync-events", help="Synchronize object events")
    sync_events_parser.add_argument("--fix", action="store_true", help="Actually fix issues (default is dry-run)")
    sync_events_parser.add_argument("--object", help="Sync specific object only")
    sync_events_parser.set_defaults(func=handle_maintenance_sync_events)

    # Clean old files
    clean_old_parser = maint_subparsers.add_parser("clean-old-files", help="Remove .old.yy backup files from project")
    clean_old_parser.add_argument("--delete", action="store_true", help="Actually delete files (default is dry-run)")
    clean_old_parser.set_defaults(func=handle_maintenance_clean_old_files)

    # Clean orphans
    clean_orphans_parser = maint_subparsers.add_parser("clean-orphans", help="Remove orphaned asset files from project")
    clean_orphans_parser.add_argument(
        "--delete", action="store_true", help="Actually delete files (default is dry-run)"
    )
    clean_orphans_parser.add_argument(
        "--skip-types", nargs="*", default=["folder"], help="Asset types to skip during cleanup"
    )
    clean_orphans_parser.set_defaults(func=handle_maintenance_clean_orphans)

    # Health check
    health_parser = maint_subparsers.add_parser("health", help="Perform environment health check")
    health_parser.set_defaults(func=handle_maintenance_health)

    # Fix issues
    fix_issues_parser = maint_subparsers.add_parser(
        "fix-issues", help="Run comprehensive auto-maintenance with fixes enabled"
    )
    fix_issues_parser.add_argument("--verbose", action="store_true", help="Show detailed progress and reports")
    fix_issues_parser.set_defaults(func=handle_maintenance_fix_issues)


def setup_runner_commands(subparsers):
    """Set up runner commands."""
    default_platform = _default_runner_platform()

    runner_parser = subparsers.add_parser("run", help="Compile and run GameMaker projects")
    runner_subparsers = runner_parser.add_subparsers(dest="runner_action", help="Runner actions")
    runner_subparsers.required = True

    # Compile command
    compile_parser = runner_subparsers.add_parser("compile", help="Compile the GameMaker project")
    compile_parser.add_argument(
        "--platform",
        default=default_platform,
        choices=["Windows", "HTML5", "macOS", "Linux", "Android", "iOS"],
        help=f"Target platform (default: {default_platform})",
    )
    compile_parser.add_argument(
        "--runtime",
        default="VM",
        help="Runtime type: VM, YYC, GMS2 VM, or GMS2 YYC (default: VM). GMRT labels are rejected until Igor CLI support is documented.",
    )
    compile_parser.add_argument("--runtime-version", help="Specific runtime version to use (e.g. 2024.1100.0.625)")
    compile_parser.set_defaults(func=handle_runner_compile)

    # Run command
    run_parser = runner_subparsers.add_parser("start", help="Compile and run the GameMaker project")
    run_parser.add_argument(
        "--platform",
        default=default_platform,
        choices=["Windows", "HTML5", "macOS", "Linux", "Android", "iOS"],
        help=f"Target platform (default: {default_platform})",
    )
    run_parser.add_argument(
        "--runtime",
        default="VM",
        help="Runtime type: VM, YYC, GMS2 VM, or GMS2 YYC (default: VM). GMRT labels are rejected until Igor CLI support is documented.",
    )
    run_parser.add_argument("--runtime-version", help="Specific runtime version to use")
    run_parser.add_argument("--background", action="store_true", help="Run in background (don't capture output)")
    run_parser.add_argument(
        "--output-location",
        default="temp",
        choices=["temp", "project"],
        help="Output location: temp (IDE-style, AppData) or project (classic output folder) (default: temp)",
    )
    run_parser.set_defaults(func=handle_runner_run)

    # Stop command
    stop_parser = runner_subparsers.add_parser("stop", help="Stop the running game")
    stop_parser.set_defaults(func=handle_runner_stop)

    # Status command
    status_parser = runner_subparsers.add_parser("status", help="Check if game is running")
    status_parser.set_defaults(func=handle_runner_status)


def setup_symbol_commands(subparsers):
    """Set up symbol/code intelligence commands."""
    symbol_parser = subparsers.add_parser("symbol", help="GML symbol indexing and code intelligence")
    symbol_subparsers = symbol_parser.add_subparsers(dest="symbol_action", help="Symbol actions")
    symbol_subparsers.required = True

    # Build index command
    build_parser = symbol_subparsers.add_parser("build", help="Build or rebuild the GML symbol index")
    build_parser.add_argument("--force", action="store_true", help="Force rebuild (ignore cache)")
    build_parser.set_defaults(func=handle_build_index)

    # Find definition command
    def_parser = symbol_subparsers.add_parser("find-definition", help="Find definition(s) of a symbol")
    def_parser.add_argument("symbol_name", help="Name of symbol to find")
    def_parser.set_defaults(func=handle_find_definition)

    # Find references command
    ref_parser = symbol_subparsers.add_parser("find-references", help="Find all references to a symbol")
    ref_parser.add_argument("symbol_name", help="Name of symbol to find references for")
    ref_parser.add_argument("--max-results", type=int, default=None, help="Keep only the first N references")
    ref_parser.add_argument("--offset", type=int, default=0, help="Skip this many references, to page through")
    ref_parser.set_defaults(func=handle_find_references)

    # List symbols command
    list_parser = symbol_subparsers.add_parser("list", help="List all symbols in the project")
    list_parser.add_argument(
        "--kind",
        choices=["function", "script", "enum", "enum_value", "macro", "globalvar", "constructor"],
        help="Filter by symbol kind",
    )
    list_parser.add_argument("--name-filter", help="Filter symbols by name (case-insensitive substring)")
    list_parser.add_argument("--file-filter", help="Filter symbols by file path (case-insensitive substring)")
    list_parser.add_argument("--max-results", type=int, default=100, help="Maximum number of results (default: 100)")
    list_parser.add_argument("--offset", type=int, default=0, help="Skip this many symbols, to page through")
    list_parser.set_defaults(func=handle_list_symbols)


# Import command handlers
from .commands.asset_commands import handle_asset_create, handle_asset_delete
from .commands.diagnostics_commands import handle_diagnostics
from .commands.event_commands import (
    handle_event_add,
    handle_event_remove,
    handle_event_duplicate,
    handle_event_list,
    handle_event_validate,
    handle_event_fix,
)
from .commands.workflow_commands import (
    handle_workflow_duplicate,
    handle_workflow_rename,
    handle_workflow_swap_sprite,
    handle_workflow_safe_delete,
)
from .commands.texture_group_commands import (
    handle_texture_groups_list,
    handle_texture_groups_show,
    handle_texture_groups_create,
    handle_texture_groups_update,
    handle_texture_groups_rename,
    handle_texture_groups_delete,
    handle_texture_groups_members,
    handle_texture_groups_assign,
)
from .commands.room_commands import (
    handle_room_layer_add,
    handle_room_layer_remove,
    handle_room_layer_list,
    handle_room_duplicate,
    handle_room_rename,
    handle_room_delete,
    handle_room_list,
    handle_room_instance_add,
    handle_room_instance_remove,
    handle_room_instance_list,
)
from .commands.maintenance_commands import (
    handle_maintenance_auto,
    handle_maintenance_lint,
    handle_maintenance_validate_json,
    handle_maintenance_list_orphans,
    handle_maintenance_prune_missing,
    handle_maintenance_validate_paths,
    handle_maintenance_dedupe_resources,
    handle_maintenance_restore_trash,
    handle_maintenance_normalize_names,
    handle_maintenance_sync_events,
    handle_maintenance_clean_old_files,
    handle_maintenance_clean_orphans,
    handle_maintenance_fix_issues,
    handle_maintenance_health,
)
from .commands.runner_commands import handle_runner_compile, handle_runner_run, handle_runner_stop, handle_runner_status
from .commands.symbol_commands import (
    handle_build_index,
    handle_find_definition,
    handle_find_references,
    handle_list_symbols,
)
from .commands.skills_commands import handle_skills_install, handle_skills_list, handle_skills_uninstall
from .commands.telemetry_commands import (
    handle_telemetry_clear,
    handle_telemetry_disable,
    handle_telemetry_enable,
    handle_telemetry_flush,
    handle_telemetry_status,
)
from .commands.doc_commands import (
    handle_doc_lookup,
    handle_doc_search,
    handle_doc_list,
    handle_doc_categories,
    handle_doc_cache_stats,
    handle_doc_cache_clear,
)
from .commands.sprite_commands import (
    handle_sprite_add_frame,
    handle_sprite_remove_frame,
    handle_sprite_duplicate_frame,
    handle_sprite_import_strip,
    handle_sprite_frame_count,
)


_NON_PROJECT_CATEGORIES = {"skills", "telemetry", "upgrade"}
_CLI_NAME_KEYS = [
    "category",
    "asset_action",
    "asset_type",
    "event_action",
    "workflow_action",
    "tg_action",
    "sprite_action",
    "room_category",
    "layer_action",
    "ops_action",
    "instance_action",
    "maintenance_action",
    "runner_action",
    "symbol_action",
    "skills_action",
    "telemetry_action",
    "doc_action",
    "cache_action",
]


def _promote_global_options(argv: list[str]) -> list[str]:
    parser = create_parser()
    current = parser
    global_tokens: list[str] = []
    remainder: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            remainder.extend(argv[index:])
            break
        option = token.split("=", 1)[0]
        action = current._option_string_actions.get(option)
        if option in {"--project-root", "--telemetry", "--json"}:
            action = parser._option_string_actions[option]
        count = 1
        if action is not None and "=" not in token:
            if action.nargs is None:
                count += 1
            elif isinstance(action.nargs, int):
                count += action.nargs
        tokens = argv[index : index + count]
        if option in {"--project-root", "--telemetry", "--json"}:
            global_tokens.extend(tokens)
        else:
            remainder.extend(tokens)
            if action is None:
                for candidate in current._actions:
                    if isinstance(candidate, argparse._SubParsersAction) and token in candidate.choices:
                        current = candidate.choices[token]
                        break
        index += count
    return global_tokens + remainder


def _first_command_token(argv: list[str]) -> str | None:
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return argv[index + 1] if index + 1 < len(argv) else None
        if token == "--json":
            index += 1
            continue
        if token in {"--project-root", "--telemetry"}:
            index += 2
            continue
        if token.startswith("--project-root=") or token.startswith("--telemetry="):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return None


def _is_non_project_command(argv: list[str]) -> bool:
    first = _first_command_token(argv)
    return first is not None and first in _NON_PROJECT_CATEGORIES


# Errors caused by the command's input (a missing file, a bad value) are reported
# in one line; anything else is a bug and keeps its traceback behind GMS_DEBUG=1.
_USER_INPUT_ERRORS = (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError, ValueError)


def _print_cli_exception(exc: Exception) -> None:
    if isinstance(exc, _USER_INPUT_ERRORS):
        print(f"[ERROR] {exc}")
        return
    print(f"[ERROR] Unexpected error: {exc}")
    if os.environ.get("GMS_DEBUG") == "1":
        import traceback

        traceback.print_exception(exc)
    else:
        print("Set GMS_DEBUG=1 and run the command again to see the traceback.")


def _installed_package_version() -> str:
    try:
        return package_version("gms-mcp")
    except PackageNotFoundError:
        return "unknown"


def _parse_args_with_json_support(
    parser: argparse.ArgumentParser, argv: list[str], *, json_output: bool, command_hint: str = "cli"
) -> argparse.Namespace:
    if not json_output:
        return parser.parse_args(argv)
    err_buf = io.StringIO()
    out_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            return parser.parse_args(argv)
    except SystemExit as exc:
        code = int(getattr(exc, "code", 1) or 0)
        stderr_text = err_buf.getvalue().strip()
        stdout_text = out_buf.getvalue().strip()
        if code == 0:
            envelope = build_cli_json_envelope(
                command=command_hint,
                ok=True,
                exit_code=0,
                message=f"{command_hint} output generated." if stdout_text else f"{command_hint} completed.",
                result={"help": stdout_text} if command_hint == "help" and stdout_text else {},
                stdout=stdout_text,
                stderr=stderr_text,
            )
            emit_cli_json(envelope)
            raise SystemExit(0) from None
        message = stderr_text.splitlines()[-1] if stderr_text else "Invalid CLI arguments"
        envelope = build_cli_json_envelope(
            command=command_hint,
            ok=False,
            exit_code=code,
            message=message,
            error={
                "code": "invalid_arguments",
                "type": "argument_error",
                "message": message,
                "details": {"argv": argv},
            },
            stdout=stdout_text,
            stderr=stderr_text,
        )
        emit_cli_json(envelope)
        raise SystemExit(code) from None


def _cli_command_name(args: argparse.Namespace) -> str:
    parts: list[str] = []
    for key in _CLI_NAME_KEYS:
        if key == "asset_type" and getattr(args, "category", None) != "asset":
            continue
        value = getattr(args, key, None)
        if not value:
            continue
        text = str(value)
        if text not in parts:
            parts.append(text)
    return ".".join(parts) if parts else "cli"


def _numeric_argument_errors(tool_name: str, args: argparse.Namespace) -> list[dict[str, str]]:
    """Apply the MCP operation model's numeric ranges to the equivalent CLI command."""
    from gms_mcp.server.validation import _OPERATION_MODELS, _validate_float_range, _validate_int_range
    from .operation_policy import canonical_operation_name

    operation = canonical_operation_name(tool_name)
    model = next(
        (model for name, model in _OPERATION_MODELS.items() if canonical_operation_name(name) == operation),
        None,
    )
    if model is None:
        return []
    values = vars(args)
    errors: list[dict[str, str]] = []
    for field_name, (minimum, maximum) in model.int_ranges.items():
        _validate_int_range(values, field_name, minimum, maximum, errors)
    for field_name, (minimum, maximum) in model.float_ranges.items():
        _validate_float_range(values, field_name, minimum, maximum, errors)
    return errors


def _execute_project_command(args: argparse.Namespace):
    """Enforce identical policy and atomic failure handling for every CLI writer."""
    from gms_mcp.server.dry_run_policy import destructive_policy_preflight
    from .transactions import GameMakerProjectTransaction, TransactionValidationError, transaction_is_active

    tool_name = _cli_command_name(args)
    blocked = destructive_policy_preflight(tool_name, args)
    if blocked is not None:
        print(f"[ERROR] {blocked['error']}")
        return blocked
    argument_errors = _numeric_argument_errors(tool_name, args)
    if argument_errors:
        details = "; ".join(f"--{error['field'].replace('_', '-')} {error['message']}" for error in argument_errors)
        print(f"[ERROR] Invalid arguments: {details}")
        return {"ok": False, "error": f"Invalid arguments: {details}", "validation_errors": argument_errors}
    if not is_project_mutation(tool_name, args):
        return args.func(args)
    from gms_mcp.server.validation import normalize_mcp_tool_arguments

    normalize_mcp_tool_arguments(tool_name, vars(args))
    root = validate_project_operation(args.project_root, args)
    # MCP CLI fallback already owns the same project lock and write journal.
    # Reuse it instead of attempting to recursively acquire that lock.
    if transaction_is_active(root):
        return args.func(args)
    tx = GameMakerProjectTransaction(root, tool_name)
    tx.begin()
    try:
        result = args.func(args)
        tx.capture_mutation_state()
        if not operation_succeeded(result):
            if not tx.rollback():
                raise TransactionValidationError(
                    "CLI operation failed and safe rollback could not restore every journaled path.",
                    details={"transaction": tx.to_dict()},
                )
            return result
        tx.commit()
        return result
    except BaseException as exc:
        if not tx.committed:
            tx.capture_mutation_state()
            if not tx.rollback():
                raise TransactionValidationError(
                    "CLI operation raised and safe rollback could not restore every journaled path.",
                    details={"transaction": tx.to_dict()},
                ) from exc
        raise
    finally:
        tx.cleanup()


def _cli_tool_family(args: argparse.Namespace) -> str:
    category = getattr(args, "category", None)
    if category:
        return str(category)
    return "meta"


def _queue_cli_event(
    *,
    telemetry_override: str,
    tool_name: str,
    tool_family: str,
    result: str,
    duration_ms: int,
    error_family: str | None = None,
    execution_mode: str = "inline",
    arguments: argparse.Namespace | None = None,
) -> None:
    if cli_telemetry_suppressed() or read_only_mode_enabled() or is_write_free_operation(tool_name, arguments or {}):
        return
    state = resolve_state(telemetry_override)
    if not queue_event(
        state=state,
        surface="cli",
        event_type="cli.command",
        action=tool_name,
        tool_name=tool_name,
        tool_family=tool_family,
        result=result,
        error_family=error_family,
        duration_ms=duration_ms,
        execution_mode=execution_mode,
    ):
        return
    maybe_start_background_flush(cli_override=telemetry_override)


def _maybe_prompt_after_cli(*, telemetry_override: str, allow_prompt: bool) -> None:
    if cli_telemetry_suppressed() or read_only_mode_enabled():
        return
    if not should_prompt_for_consent(cli_override=telemetry_override, allow_prompt=allow_prompt):
        return
    enabled = prompt_for_consent()
    if enabled:
        from gms_mcp.telemetry import emit_consent_changed

        emit_consent_changed("enable", cli_override=telemetry_override)


def _maybe_print_update_notice(*, category: str | None, json_output: bool) -> None:
    if json_output or cli_telemetry_suppressed() or read_only_mode_enabled():
        return
    if category in {"upgrade", "telemetry"}:
        return
    try:
        from gms_mcp.update_notifier import get_cli_update_notice

        notice = get_cli_update_notice()
        if notice:
            print(notice, file=sys.stderr)
    except Exception:
        return


def main():
    """Main entry point for the master CLI."""
    argv = _promote_global_options(sys.argv[1:])
    parser = create_parser()
    telemetry_override = extract_cli_override(argv)
    json_output = "--json" in argv

    # Allow help/version from any directory without requiring project discovery.
    if any(a in ("-h", "--help", "--version") for a in argv):
        start = time.monotonic()
        if "--version" in argv and json_output and not any(a in ("-h", "--help") for a in argv):
            pkg_version = _installed_package_version()
            emit_cli_json(
                build_cli_json_envelope(
                    command="version",
                    ok=True,
                    exit_code=0,
                    message=f"gms {pkg_version}",
                    result={
                        "version": pkg_version,
                        "package_version": pkg_version,
                        "schema_version": CLI_JSON_SCHEMA_VERSION,
                    },
                )
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name="version",
                tool_family="meta",
                result="ok",
                duration_ms=duration_ms,
            )
            return True
        try:
            _parse_args_with_json_support(
                parser,
                argv,
                json_output=json_output,
                command_hint="version"
                if "--version" in argv and not any(a in ("-h", "--help") for a in argv)
                else "help",
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            tool_name = "version" if "--version" in argv else "help"
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family="meta",
                result="ok",
                duration_ms=duration_ms,
            )
            return True
        except SystemExit as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            code = int(getattr(e, "code", 1) or 0)
            tool_name = "version" if "--version" in argv else "help"
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family="meta",
                result="ok" if code == 0 else "error",
                # Help exits non-zero only when argparse rejects the command line around it.
                error_family=None if code == 0 else "validation",
                duration_ms=duration_ms,
            )
            if json_output and code != 0:
                raise
            return code == 0

    # Skills and telemetry commands don't require a GameMaker project
    if _is_non_project_command(argv):
        args = _parse_args_with_json_support(parser, argv, json_output=json_output)
        json_output = bool(getattr(args, "json_output", json_output))
        start = time.monotonic()
        tool_name = _cli_command_name(args)
        tool_family = _cli_tool_family(args)
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        try:
            if json_output:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    result = _execute_project_command(args)
            else:
                result = _execute_project_command(args)
            duration_ms = int((time.monotonic() - start) * 1000)
            ok = operation_succeeded(result)
            if json_output:
                emit_cli_json(
                    build_cli_json_envelope(
                        command=tool_name,
                        result=result,
                        ok=ok,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            if getattr(args, "category", None) != "telemetry":
                _queue_cli_event(
                    telemetry_override=telemetry_override,
                    tool_name=tool_name,
                    tool_family=tool_family,
                    result="ok" if ok else "error",
                    error_family=None if ok else classify_returned_failure(result),
                    duration_ms=duration_ms,
                    arguments=args,
                )
                if not json_output:
                    _maybe_prompt_after_cli(
                        telemetry_override=telemetry_override,
                        allow_prompt=ok and not is_write_free_operation(tool_name, args),
                    )
                    _maybe_print_update_notice(category=getattr(args, "category", None), json_output=json_output)
            return ok
        except Exception as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family=tool_family,
                result="error",
                error_family=classify_error_family(e),
                duration_ms=duration_ms,
                arguments=args,
            )
            if json_output:
                emit_cli_json(
                    build_cli_exception_envelope(
                        command=tool_name,
                        exc=e,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            else:
                print(f"[ERROR] {e}")
            if isinstance(e, GMSError):
                raise
            return False

    args = _parse_args_with_json_support(parser, argv, json_output=json_output)
    json_output = bool(getattr(args, "json_output", json_output))
    tool_name = _cli_command_name(args)
    tool_family = _cli_tool_family(args)

    try:
        project_dir = resolve_project_directory(args.project_root).resolve()
        approved = os.environ.get("GMS_MCP_APPROVED_PROJECT_ROOT")
        if approved is not None and project_dir != Path(approved).resolve():
            raise ValueError("Resolved project directory differs from GMS_MCP_APPROVED_PROJECT_ROOT")
    except Exception as e:
        if json_output:
            emit_cli_json(build_cli_exception_envelope(command=tool_name, exc=e))
        else:
            print(f"[ERROR] {e}")
        if isinstance(e, GMSError):
            raise
        return False

    # Run the CLI from the resolved directory so all helper modules can keep using relative paths.
    previous_cwd = Path.cwd()
    os.chdir(project_dir)

    try:
        # One resolver decides the project file for every command.
        try:
            find_yyp(project_dir)
        except GMSError as e:
            if json_output:
                emit_cli_json(build_cli_exception_envelope(command=tool_name, exc=e))
            else:
                print(f"[ERROR] {e.message}")
            raise

        # Normalize project_root after chdir so downstream handlers resolve correctly.
        # (If the user passed --project-root gamemaker from repo root, leaving it as-is would resolve to gamemaker/gamemaker)
        args.project_root = "."
        telemetry_override = getattr(args, "telemetry", telemetry_override)
        start = time.monotonic()
        out_buf = io.StringIO()
        err_buf = io.StringIO()

        # Route to appropriate handler
        try:
            if json_output:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    result = _execute_project_command(args)
            else:
                result = _execute_project_command(args)
            duration_ms = int((time.monotonic() - start) * 1000)
            ok = operation_succeeded(result)
            if json_output:
                emit_cli_json(
                    build_cli_json_envelope(
                        command=tool_name,
                        result=result,
                        ok=ok,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family=tool_family,
                result="ok" if ok else "error",
                error_family=None if ok else classify_returned_failure(result),
                duration_ms=duration_ms,
                arguments=args,
            )
            if not json_output:
                _maybe_prompt_after_cli(
                    telemetry_override=telemetry_override,
                    allow_prompt=ok
                    and getattr(args, "category", None) != "telemetry"
                    and not is_write_free_operation(tool_name, args),
                )
                _maybe_print_update_notice(category=getattr(args, "category", None), json_output=json_output)
            return ok
        except GMSError as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family=tool_family,
                result="error",
                error_family=classify_error_family(e),
                duration_ms=duration_ms,
                arguments=args,
            )
            if json_output:
                emit_cli_json(
                    build_cli_exception_envelope(
                        command=tool_name,
                        exc=e,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            else:
                print(f"[ERROR] {e.message}")
            raise
        except KeyboardInterrupt as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family=tool_family,
                result="cancelled",
                error_family="cancelled",
                duration_ms=duration_ms,
                arguments=args,
            )
            if json_output:
                emit_cli_json(
                    build_cli_exception_envelope(
                        command=tool_name,
                        exc=e,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            else:
                print("\n[WARN]  Operation cancelled by user")
            raise SystemExit(130) from e
        except Exception as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            _queue_cli_event(
                telemetry_override=telemetry_override,
                tool_name=tool_name,
                tool_family=tool_family,
                result="error",
                error_family=classify_error_family(e),
                duration_ms=duration_ms,
                arguments=args,
            )
            if json_output:
                emit_cli_json(
                    build_cli_exception_envelope(
                        command=tool_name,
                        exc=e,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
                )
            else:
                _print_cli_exception(e)
            return False
    finally:
        os.chdir(previous_cwd)


if __name__ == "__main__":
    try:
        success = main()
        sys.exit(0 if success else 1)
    except GMSError as e:
        sys.exit(e.exit_code)
    except Exception:
        sys.exit(1)
