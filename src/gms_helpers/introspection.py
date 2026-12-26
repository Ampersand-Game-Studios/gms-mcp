"""
Introspection helpers for GameMaker projects.
Provides functions to list assets, read asset data, search for references,
and build project indices and asset dependency graphs.

This module is designed for production use with comprehensive error handling,
support for all GameMaker asset types, and deep analysis capabilities.
"""

import json
import os
import re
from pathlib import Path, PureWindowsPath
from functools import partial
from typing import Dict, List, Any, Optional, Set, Tuple, cast
from dataclasses import dataclass, field

from .utils import find_yyp, load_json_loose, read_project_data
from .bounded_regex import search_file_lines
from .exceptions import ProjectNotFoundError, ValidationError
from .path_safety import FileMemory, _plain_descendant, project_child_path, project_files


# =============================================================================
# Asset Type Definitions
# =============================================================================

# Complete mapping of GameMaker folder names to singular asset types
ASSET_TYPE_MAP = {
    # Core asset types
    "scripts": "script",
    "objects": "object",
    "sprites": "sprite",
    "rooms": "room",
    "sounds": "sound",
    "fonts": "font",
    "shaders": "shader",
    "paths": "path",
    "timelines": "timeline",
    "tilesets": "tileset",
    "animcurves": "animcurve",
    "sequences": "sequence",
    "notes": "note",
    "folders": "folder",
    # Extension and datafile types
    "extensions": "extension",
    "datafiles": "includedfile",
    # Additional types that may appear
    "particlesystems": "particlesystem",
}

# GML patterns for deep reference scanning
GML_REFERENCE_PATTERNS = {
    "instance_create": [
        r"instance_create_layer\s*\([^,]+,\s*[^,]+,\s*[^,]+,\s*(\w+)\s*\)",
        r"instance_create_depth\s*\([^,]+,\s*[^,]+,\s*[^,]+,\s*(\w+)\s*\)",
        r"instance_create\s*\([^,]+,\s*[^,]+,\s*(\w+)\s*\)",
    ],
    "sprite_assignment": [
        r"sprite_index\s*=\s*(\w+)",
        r"sprite_set\s*\([^,]+,\s*(\w+)\s*\)",
        r"draw_sprite(?:_ext)?\s*\(\s*(\w+)\s*,",
    ],
    "sound_play": [
        r"audio_play_sound\s*\(\s*(\w+)\s*,",
        r"audio_play_sound_at\s*\(\s*(\w+)\s*,",
        r"audio_play_sound_on\s*\([^,]+,\s*(\w+)\s*,",
    ],
    "room_goto": [
        r"room_goto\s*\(\s*(\w+)\s*\)",
        r"room_goto_previous\s*\(\s*\)",
        r"room_goto_next\s*\(\s*\)",
        r"room\s*=\s*(\w+)",
    ],
    "font_set": [
        r"draw_set_font\s*\(\s*(\w+)\s*\)",
        r"font_add\s*\(\s*(\w+)\s*,",
    ],
    "shader_set": [
        r"shader_set\s*\(\s*(\w+)\s*\)",
        r"shader_is_compiled\s*\(\s*(\w+)\s*\)",
    ],
    "path_assign": [
        r"path_start\s*\(\s*(\w+)\s*,",
        r"mp_grid_path\s*\([^,]+,\s*(\w+)\s*,",
    ],
    "timeline_assign": [
        r"timeline_index\s*=\s*(\w+)",
    ],
    "tileset_assign": [
        r"tilemap_set\s*\([^,]+,\s*(\w+)\s*,",
        r"layer_tilemap_create\s*\([^,]+,\s*[^,]+,\s*[^,]+,\s*(\w+)\s*,",
    ],
    "sequence_create": [
        r"sequence_create\s*\(\s*(\w+)\s*\)",
        r"layer_sequence_create\s*\([^,]+,\s*[^,]+,\s*[^,]+,\s*(\w+)\s*\)",
    ],
    "script_execute": [
        r"script_execute\s*\(\s*(\w+)\s*",
        r"script_execute_ext\s*\(\s*(\w+)\s*",
    ],
    "asset_get": [
        r"asset_get_index\s*\(\s*[\"'](\w+)[\"']\s*\)",
        r"asset_get_type\s*\(\s*[\"'](\w+)[\"']\s*\)",
    ],
}


# =============================================================================
# Helper Functions
# =============================================================================


def _safe_project_path(project_root: Path, raw_path: str | Path) -> Optional[Path]:
    """Resolve one project-relative path without permitting traversal or symlink escape."""
    raw = str(raw_path).strip()
    windows_path = PureWindowsPath(raw)
    if (
        not raw
        or Path(raw).is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or windows_path.root
        or ".." in Path(raw).parts
        or ".." in windows_path.parts
    ):
        return None
    try:
        return project_child_path(
            raw.replace("\\", "/"),
            project_root=project_root,
            kind="project file path",
        )
    except (OSError, ValueError, ValidationError):
        return None


class ProjectPaths:
    """``_safe_project_path`` for many paths of one operation, looking at each directory once."""

    def __init__(self, project_root: Path):
        self.root = Path(project_root).resolve()
        self._root_text = os.fspath(self.root)
        self._plain_directories: set[str] = set()

    def resolve(self, raw_path: str | Path) -> Optional[Path]:
        raw = str(raw_path)
        # Anything that could be a drive, a traversal or a Windows path takes the full check.
        if raw == raw.strip() and "\\" not in raw and ":" not in raw:
            plain = _plain_descendant(self._root_text, raw, self._plain_directories)
            if plain is not None:
                return Path(plain)
        return _safe_project_path(self.root, raw)

    def relative(self, raw_path: str | Path) -> Optional[str]:
        candidate = self.resolve(raw_path)
        if candidate is None:
            return None
        text = os.fspath(candidate)
        prefix = self._root_text.rstrip("/") + "/"
        if os.name != "nt" and text.startswith(prefix):
            return text[len(prefix) :]
        try:
            return candidate.relative_to(self.root).as_posix()
        except ValueError:
            return None


def _find_yyp(project_root: Path) -> Optional[Path]:
    """The project's single .yyp, or None when there is none; several .yyp files raise."""
    try:
        candidate = find_yyp(project_root)
    except ProjectNotFoundError:
        return None
    return _safe_project_path(project_root, candidate.name)


def _safe_load_yyp(project_root: Path) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """Safely load the .yyp file and return both path and data, which callers only read."""
    yyp_path = _find_yyp(project_root)
    if not yyp_path:
        return None, None
    return yyp_path, read_project_data(yyp_path)


def _infer_asset_type(path: str) -> str:
    """Infer asset type from its path."""
    parts = path.replace("\\", "/").split("/")
    if len(parts) < 1:
        return "unknown"

    type_folder = parts[0].lower()
    return ASSET_TYPE_MAP.get(type_folder, type_folder.rstrip("s"))


# =============================================================================
# Core Introspection Functions
# =============================================================================


def list_assets_by_type(
    project_root: Path,
    asset_type_filter: Optional[str] = None,
    include_included_files: bool = True,
    name_contains: Optional[str] = None,
    folder_prefix: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    List all assets from the .yyp file, categorized by type.

    Args:
        project_root: Path to the GameMaker project root.
        asset_type_filter: Optional type to filter by (e.g., 'script', 'object', 'extension').
        include_included_files: Whether to include IncludedFiles (datafiles) in the listing.
        name_contains: Optional string to filter asset names by (case-insensitive).
        folder_prefix: Optional string to filter asset paths by (case-insensitive).

    Returns:
        Dict mapping asset types to lists of asset info dicts.
        Each asset dict contains: name, path, type, and optionally additional metadata.
    """
    yyp_path, yyp_data = _safe_load_yyp(project_root)
    if not yyp_data:
        return {}

    assets: Dict[str, List[Dict[str, Any]]] = {}

    paths = ProjectPaths(project_root)
    # Prep filters
    name_filter = name_contains.lower() if name_contains else None
    folder_filter = folder_prefix.lower() if folder_prefix else None

    # Process standard resources
    for res in yyp_data.get("resources", []):
        res_id = res.get("id", {})
        name = res_id.get("name")
        path = res_id.get("path")

        if not name or not path:
            continue

        safe_path = paths.relative(path)
        if safe_path is None:
            continue

        inferred_type = _infer_asset_type(safe_path)

        if asset_type_filter and inferred_type != asset_type_filter:
            continue

        # Apply name filter
        if name_filter and name_filter not in name.lower():
            continue

        # Apply folder filter: a path prefix, or whole path segments inside it (never a partial name).
        if folder_filter and not safe_path.lower().startswith(folder_filter):
            if f"/{folder_filter.strip('/')}/" not in f"/{safe_path.lower()}":
                continue

        if inferred_type not in assets:
            assets[inferred_type] = []

        assets[inferred_type].append({"name": name, "path": safe_path, "type": inferred_type})

    # Process IncludedFiles (datafiles) separately - they have a different structure
    if include_included_files and (not asset_type_filter or asset_type_filter == "includedfile"):
        included_files = yyp_data.get("IncludedFiles", [])
        if included_files:
            if "includedfile" not in assets:
                assets["includedfile"] = []

            for inc_file in included_files:
                # IncludedFiles have a different structure than regular resources
                name = inc_file.get("name", inc_file.get("fileName", ""))
                file_path = inc_file.get("filePath", "")

                if not name:
                    continue

                # Apply name filter
                if name_filter and name_filter not in name.lower():
                    continue

                # Apply folder filter. GameMaker stores the containing directory in filePath.
                full_path = f"{(file_path or 'datafiles').rstrip('/')}/{name}"
                safe_path = paths.relative(full_path)
                if safe_path is None:
                    continue
                if folder_filter and folder_filter not in full_path.lower():
                    continue

                assets["includedfile"].append(
                    {
                        "name": name,
                        "path": safe_path,
                        "type": "includedfile",
                        "copy_to_mask": inc_file.get("CopyToMask", -1),
                        "resource_type": inc_file.get("resourceType", "GMIncludedFile"),
                    }
                )

    # Sort each list by name
    for t in assets:
        assets[t].sort(key=lambda x: x["name"].lower())

    return assets


def list_asset_folders(project_root: Path, name_contains: Optional[str] = None) -> List[Dict[str, Any]]:
    """List the asset-browser folders recorded in the .yyp, by name and folder path."""
    _, yyp_data = _safe_load_yyp(project_root)
    if not yyp_data:
        return []
    name_filter = name_contains.lower() if name_contains else None
    folders = []
    for folder in yyp_data.get("Folders", []) or []:
        if not isinstance(folder, dict):
            continue
        name = folder.get("name")
        folder_path = folder.get("folderPath")
        if not isinstance(name, str) or not isinstance(folder_path, str):
            continue
        if name_filter and name_filter not in folder_path.lower():
            continue
        folders.append({"name": name, "path": folder_path, "type": "folder"})
    folders.sort(key=lambda item: item["path"].lower())
    return folders


def get_asset_yy_path(project_root: Path, asset_identifier: str) -> Optional[Path]:
    """
    Resolve an asset identifier to its .yy file path.

    Args:
        project_root: Path to the GameMaker project root.
        asset_identifier: Either an asset name (e.g., "o_player") or a relative path.

    Returns:
        Path to the .yy file, or None if not found.
    """
    # If it's already a path
    if "/" in asset_identifier or "\\" in asset_identifier or asset_identifier.endswith(".yy"):
        p = _safe_project_path(project_root, asset_identifier)
        if p is None:
            return None
        if p.exists() and p.suffix == ".yy":
            return p

    # Search by name in .yyp
    _, yyp_data = _safe_load_yyp(project_root)
    if not yyp_data:
        return None

    for res in yyp_data.get("resources", []):
        res_id = res.get("id", {})
        if res_id.get("name") == asset_identifier:
            path = res_id.get("path")
            if path:
                full_path = _safe_project_path(project_root, path)
                if full_path is None:
                    return None
                if full_path.exists():
                    return full_path

    return None


def read_asset_yy(project_root: Path, asset_identifier: str) -> Optional[Dict[str, Any]]:
    """
    Read the .yy JSON data for a given asset.

    Args:
        project_root: Path to the GameMaker project root.
        asset_identifier: Either an asset name or path.

    Returns:
        The parsed JSON content of the .yy file, or None if not found.
    """
    yy_path = get_asset_yy_path(project_root, asset_identifier)
    if not yy_path or not yy_path.exists():
        return None

    return load_json_loose(yy_path)


_MAX_LISTED_ROOM_INSTANCES = 60
_CODE_SUFFIXES = {".gml", ".fsh", ".vsh", ".txt", ".md", ".json", ".ini", ".csv"}
_MAX_CODE_CHARS = 60_000


def _relative_to_project(project_root: Path, path: Path) -> Optional[str]:
    """Express a path already resolved inside the project relative to it."""
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _line_count(path: Path) -> Optional[int]:
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


def _reference_name(reference: Any) -> Optional[str]:
    return reference.get("name") if isinstance(reference, dict) and isinstance(reference.get("name"), str) else None


def read_project_text_file(project_root: Path, relative_path: str) -> Optional[Dict[str, Any]]:
    """Read one code or text file inside the project, capped so a huge file cannot flood a caller."""
    path = _safe_project_path(project_root, relative_path)
    if path is None or path.suffix.lower() not in _CODE_SUFFIXES or path.is_symlink() or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > _MAX_CODE_CHARS
    return {
        "path": _relative_to_project(project_root, path),
        "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
        "code": text[:_MAX_CODE_CHARS],
        "truncated": truncated,
    }


def describe_asset(
    project_root: Path,
    asset_identifier: str,
    *,
    yy_data: Optional[Dict[str, Any]] = None,
    yy_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Summarise an asset from its .yy: type, folder, and the code files that hold its behaviour."""
    resolved_path = yy_path if yy_path is not None else get_asset_yy_path(project_root, asset_identifier)
    if resolved_path is None:
        return None
    data = yy_data if yy_data is not None else (load_json_loose(resolved_path) if resolved_path.exists() else None)
    if not isinstance(data, dict):
        return None
    directory = resolved_path.parent
    summary: Dict[str, Any] = {
        "name": data.get("name") or resolved_path.stem,
        "asset_type": _infer_asset_type(_relative_to_project(project_root, resolved_path) or ""),
        "path": _relative_to_project(project_root, resolved_path),
        "folder": data.get("parent", {}).get("path") if isinstance(data.get("parent"), dict) else None,
    }

    def code_file(path: Path) -> Dict[str, Any]:
        return {"file": _relative_to_project(project_root, path), "lines": _line_count(path)}

    if isinstance(data.get("eventList"), list):
        from .event_model import event_display_name, event_filename_from_entry

        events = []
        for entry in data["eventList"]:
            if not isinstance(entry, dict):
                continue
            try:
                file_path = directory / event_filename_from_entry(entry)
            except Exception:  # noqa: BLE001 - an event this model cannot name is still listed
                events.append({"event": "unknown", "event_type": entry.get("eventType")})
                continue
            events.append({"event": event_display_name(entry), **code_file(file_path)})
        summary["events"] = events
        summary["sprite"] = _reference_name(data.get("spriteId"))
        summary["parent_object"] = _reference_name(data.get("parentObjectId"))
    else:
        code_files = sorted(
            path for path in directory.iterdir() if path.is_file() and path.suffix.lower() in {".gml", ".fsh", ".vsh"}
        )
        if code_files:
            summary["code_files"] = [code_file(path) for path in code_files]
    if isinstance(data.get("layers"), list):
        layers = [layer for layer in _iter_room_layers(data["layers"]) if isinstance(layer, dict)]
        summary["layers"] = [layer.get("name") for layer in layers]
        summary["instances"] = sum(len(layer.get("instances") or []) for layer in layers)
        # Which objects are in the room, by layer. Named individually while that stays short;
        # a room with hundreds of instances gets a count per object instead.
        placed: Dict[str, Any] = {}
        for layer in layers:
            instances = [item for item in layer.get("instances") or [] if isinstance(item, dict)]
            if not instances:
                continue
            if summary["instances"] <= _MAX_LISTED_ROOM_INSTANCES:
                by_object: Dict[str, List[str]] = {}
                for item in instances:
                    obj_name = _reference_name(item.get("objectId")) or "unknown"
                    by_object.setdefault(obj_name, []).append(str(item.get("name")))
                placed[str(layer.get("name"))] = by_object
            else:
                counts: Dict[str, int] = {}
                for item in instances:
                    name = _reference_name(item.get("objectId")) or "unknown"
                    counts[name] = counts.get(name, 0) + 1
                placed[str(layer.get("name"))] = counts
        summary["instances_by_layer"] = placed
        order = data.get("instanceCreationOrder")
        if isinstance(order, list) and len(order) <= _MAX_LISTED_ROOM_INSTANCES:
            summary["creation_order"] = [_reference_name(item) for item in order]
        settings = data.get("roomSettings")
        if not isinstance(settings, dict):
            settings = {}
        summary["size"] = [settings.get("Width"), settings.get("Height")]
    if isinstance(data.get("frames"), list):
        summary["frames"] = len(data["frames"])
        summary["size"] = [data.get("width"), data.get("height")]
    return summary


def asset_code_uses(project_root: Path, asset_name: str, asset_types: Dict[str, str]) -> List[Dict[str, str]]:
    """List the assets that ``asset_name``'s own code names, using the same token rules as safe delete."""
    from .reference_scanner import count_gml_identifier, read_gml_source

    summary = describe_asset(project_root, asset_name)
    if summary is None:
        return []
    found: Dict[str, None] = {}
    for entry in [*summary.get("events", []), *summary.get("code_files", [])]:
        path = _safe_project_path(project_root, entry.get("file") or "")
        if path is None or not path.is_file():
            continue
        try:
            source = read_gml_source(path)
        except OSError:
            continue
        candidates = set(re.findall(r"[A-Za-z_]\w*", source)) & asset_types.keys()
        for candidate in sorted(candidates - {asset_name}):
            if candidate not in found and count_gml_identifier(source, candidate) > 0:
                found[candidate] = None
    return [{"asset": name, "type": asset_types[name], "relation": "code_reference"} for name in found]


def closest_asset_names(project_root: Path, asset_identifier: str, limit: int = 5) -> List[str]:
    """Suggest registered asset names close to one that was not found."""
    import difflib

    _, yyp_data = _safe_load_yyp(project_root)
    names = [
        resource.get("id", {}).get("name")
        for resource in (yyp_data or {}).get("resources", [])
        if isinstance(resource, dict)
    ]
    names = [name for name in names if isinstance(name, str)]
    wanted = Path(asset_identifier.replace("\\", "/")).stem
    close = difflib.get_close_matches(wanted, names, n=limit, cutoff=0.6)
    if len(close) < limit:
        close += [name for name in names if wanted.lower() in name.lower() and name not in close][: limit - len(close)]
    return close


def search_references(
    project_root: Path,
    pattern: str,
    *,
    scope: str = "all",
    is_regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 100,
) -> List[Dict[str, Any]]:
    """
    Search for a pattern in project files.

    Args:
        project_root: Path to the GameMaker project root.
        pattern: The search pattern (literal string or regex).
        scope: Search scope - 'all', 'gml', 'yy', 'scripts', 'objects', 'extensions', 'datafiles'.
        is_regex: Whether pattern is a regular expression.
        case_sensitive: Whether search is case-sensitive.
        max_results: Maximum number of results to return.

    Returns:
        List of match dicts containing: file, line, match, context.
    """
    folder, suffixes = {
        "gml": ("", (".gml",)),
        "yy": ("", (".yy",)),
        "scripts": ("scripts", (".gml",)),
        "objects": ("objects", (".gml",)),
        "extensions": ("extensions", ()),
        "datafiles": ("datafiles", ()),
    }.get(scope, ("", (".gml", ".yy", ".yyp")))
    skipped = {".git", "node_modules", ".cursor", ".gms_mcp", "__pycache__"}
    listed = project_files(project_root, suffixes, below=folder, skip=lambda name, _at_root: name in skipped)
    if len(suffixes) > 1:
        # All the code comes first, then the asset files, then the project file.
        listed.sort(key=lambda path: suffixes.index(path[path.rindex(".") :].lower()))
    paths = ProjectPaths(project_root)
    searched = [path for path in map(paths.resolve, listed) if path is not None]
    if max_results <= 0:
        return []
    try:
        matches = search_file_lines(
            pattern,
            [os.fspath(path) for path in searched],
            literal=not is_regex,
            flags=0 if case_sensitive else re.IGNORECASE,
            max_matches=max_results,
        )
    except re.error as exc:
        return [{"error": f"Invalid regex: {exc}"}]
    except ValueError as exc:
        return [{"error": f"Regex search failed: {exc}"}]
    return [
        {
            "file": searched[index].relative_to(paths.root).as_posix(),
            "line": number,
            "match": matched,
            "context": _context_around(line.strip(), matched),
        }
        for index, number, matched, line in matches
    ]


def _context_around(line: str, matched: str, width: int = 200) -> str:
    """The line, or for a very long one (minified data) the part around the match, marked with …."""
    if len(line) <= width:
        return line
    at = max(0, line.find(matched)) if matched else 0
    start = max(0, min(at - width // 4, len(line) - width))
    window = line[start : start + width]
    return ("…" if start else "") + window + ("…" if start + width < len(line) else "")


# =============================================================================
# Project Index and Asset Graph
# =============================================================================


def build_project_index(project_root: Path) -> Dict[str, Any]:
    """
    Build a comprehensive index of the project.

    Returns a complete snapshot of the project structure including:
    - All assets by type (including extensions and datafiles)
    - Folder structure
    - Audio groups, texture groups
    - Room order
    - Project metadata
    """
    yyp_path, yyp_data = _safe_load_yyp(project_root)
    if not yyp_data:
        return {"error": "Could not load project file"}

    assets_by_type = list_assets_by_type(project_root, include_included_files=True)

    # Extract folders
    folders = []
    raw_folders = yyp_data.get("Folders", None)
    if raw_folders is None:
        raw_folders = yyp_data.get("folders", [])
    for f in raw_folders:
        if not isinstance(f, dict):
            continue
        folders.append({"name": f.get("name"), "path": f.get("folderPath")})

    # Extract room order
    room_order = []
    raw_room_order = yyp_data.get("RoomOrderNodes", None)
    if raw_room_order is None:
        raw_room_order = yyp_data.get("roomOrderNodes", [])
    for node in raw_room_order:
        if not isinstance(node, dict):
            continue
        room_id = node.get("roomId", {})
        if room_id.get("name"):
            room_order.append(room_id.get("name"))

    # Extract audio groups
    raw_audio_groups = yyp_data.get("AudioGroups", None)
    if raw_audio_groups is None:
        raw_audio_groups = yyp_data.get("audioGroups", [])
    audio_groups = [
        {"name": ag.get("name"), "targets": ag.get("targets")} for ag in raw_audio_groups if isinstance(ag, dict)
    ]

    # Extract texture groups
    raw_texture_groups = yyp_data.get("TextureGroups", None)
    if raw_texture_groups is None:
        raw_texture_groups = yyp_data.get("textureGroups", [])
    texture_groups = [tg for tg in (raw_texture_groups or []) if isinstance(tg, dict)]

    # Extract configs (leaf names from the .yyp "configs" tree, excluding root "Default")
    configs: List[str] = []
    configs_root = yyp_data.get("configs")
    if isinstance(configs_root, dict):
        seen_cfgs: Set[str] = set()

        def _walk_cfg(node: Any) -> None:
            if not isinstance(node, dict):
                return
            name = node.get("name")
            children = node.get("children") or []
            if not children:
                if isinstance(name, str) and name and name != "Default" and name not in seen_cfgs:
                    seen_cfgs.add(name)
                    configs.append(name)
                return
            for child in children:
                _walk_cfg(child)

        _walk_cfg(configs_root)

    # Project metadata
    metadata = yyp_data.get("MetaData", {})

    return {
        "project_name": yyp_path.stem if yyp_path else "Unknown",
        "project_path": ".",
        "ide_version": metadata.get("IDEVersion", "Unknown"),
        "configs": configs,
        "assets": assets_by_type,
        "folders": folders,
        "room_order": room_order,
        "audio_groups": audio_groups,
        "texture_groups": texture_groups,
        "total_assets": sum(len(l) for l in assets_by_type.values()),
        "asset_counts": {k: len(v) for k, v in assets_by_type.items()},
    }


def build_asset_graph(project_root: Path, *, deep: bool = False, include_code_refs: bool = False) -> Dict[str, Any]:
    """
    Build a dependency graph of assets.

    Args:
        project_root: Path to the GameMaker project root.
        deep: If True, parse all GML code for references (slower but more complete).
        include_code_refs: Alias for deep (kept for backwards compatibility).

    Returns:
        Dict containing nodes (assets) and edges (relationships).
        Edge relations include: parent, sprite, sound, room, font, shader, path,
        tileset, timeline, sequence, script, code_reference.
    """
    use_deep = deep or include_code_refs

    assets_by_type = list_assets_by_type(project_root, include_included_files=True)
    nodes = []
    edges = []
    seen_edges: Set[Tuple[str, str, str]] = set()

    # Build a name->type lookup for code reference resolution
    asset_names: Dict[str, str] = {}
    for asset_type, asset_list in assets_by_type.items():
        for asset in asset_list:
            asset_names[asset["name"]] = asset_type

    def add_edge(from_name: str, to_name: str, relation: str):
        """Add edge if not duplicate."""
        key = (from_name, to_name, relation)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append({"from": from_name, "to": to_name, "relation": relation})

    # Process all assets
    for asset_type, asset_list in assets_by_type.items():
        for asset in asset_list:
            nodes.append({"id": asset["name"], "type": asset["type"], "path": asset["path"]})

            # Parse .yy for structural references. Included files have no .yy, and asking for
            # one by a non-.yy path falls back to a name search that re-reads the whole .yyp.
            if not asset["path"].endswith(".yy") or asset_type not in _TYPES_WITH_YY_REFERENCES:
                continue
            yy_path = get_asset_yy_path(project_root, asset["path"])
            if yy_path:
                for to_name, relation in _YY_REFERENCES[asset_type](yy_path):
                    add_edge(asset["name"], to_name, relation)

    # Deep mode: scan GML for code references
    if use_deep:
        _scan_gml_references(project_root, asset_names, add_edge)

    return {"nodes": nodes, "edges": edges, "node_count": len(nodes), "edge_count": len(edges), "deep_scan": use_deep}


def dense_asset_graph(graph: Dict[str, Any]) -> Dict[str, Any]:
    """Every node and edge of ``build_asset_graph``'s result, each shared part written once.

    - ``assets``: ``{type: {folder: [name]}}``, one node per name whose path is
      ``<folder>/<name>/<name>.yy``;
    - ``included_files``: ``{folder: [name]}``, one includedfile node per name, path ``<folder>/<name>``;
    - ``other_nodes``: any node named otherwise, as built;
    - ``edges``: ``{relation: {from: [to]}}``.

    Name lists are sorted and write numbered runs as brace ranges (see dense.name_ranges), so
    the nodes and edges come back as sets: every one is there, in name order.
    """
    from .dense import name_ranges

    assets: Dict[str, Dict[str, List[str]]] = {}
    included: Dict[str, List[str]] = {}
    other: List[Dict[str, Any]] = []
    for node in graph["nodes"]:
        name, kind, path = str(node["id"]), str(node["type"]), str(node["path"])
        folder, _, leaf = path.rpartition("/")
        if kind == "includedfile" and leaf == name and folder:
            included.setdefault(folder, []).append(name)
            continue
        parent, _, own = folder.rpartition("/")
        if leaf == f"{name}.yy" and own == name and parent:
            assets.setdefault(kind, {}).setdefault(parent, []).append(name)
            continue
        other.append(node)
    edges: Dict[str, Dict[str, List[str]]] = {}
    for edge in graph["edges"]:
        edges.setdefault(str(edge["relation"]), {}).setdefault(str(edge["from"]), []).append(str(edge["to"]))
    result: Dict[str, Any] = {
        "node_count": graph["node_count"],
        "edge_count": graph["edge_count"],
        "deep_scan": graph["deep_scan"],
        "assets": {
            kind: {folder: name_ranges(names) for folder, names in sorted(folders.items())}
            for kind, folders in sorted(assets.items())
        },
    }
    if included:
        result["included_files"] = {folder: name_ranges(names) for folder, names in sorted(included.items())}
    if other:
        result["other_nodes"] = other
    result["edges"] = {
        relation: {source: name_ranges(targets) for source, targets in sorted(sources.items())}
        for relation, sources in sorted(edges.items())
    }
    return result


_TYPES_WITH_YY_REFERENCES = frozenset({"object", "tileset", "room", "sequence", "extension"})


def _yy_references(asset_type: str, yy_path: str) -> List[Tuple[str, str]]:
    """The ``(name, relation)`` pairs one .yy file refers to, in file order."""
    found: List[Tuple[str, str]] = []
    yy_data = load_json_loose(Path(yy_path), for_writing=False)
    if yy_data:
        _extract_yy_references(
            {"name": "", "type": asset_type}, yy_data, lambda _source, name, relation: found.append((name, relation))
        )
    return found


_YY_REFERENCES = {kind: FileMemory(partial(_yy_references, kind)) for kind in _TYPES_WITH_YY_REFERENCES}


def _extract_yy_references(asset: Dict, yy_data: Dict, add_edge):
    """Extract references from a .yy file structure."""
    asset_name = asset["name"]
    asset_type = asset["type"]

    # Object references
    if asset_type == "object":
        # Parent object
        parent = yy_data.get("parentObjectId")
        if parent and parent.get("name"):
            add_edge(asset_name, parent["name"], "parent")

        # Sprite
        sprite = yy_data.get("spriteId")
        if sprite and sprite.get("name"):
            add_edge(asset_name, sprite["name"], "sprite")

        # Sprite mask
        mask = yy_data.get("spriteMaskId")
        if mask and mask.get("name"):
            add_edge(asset_name, mask["name"], "sprite_mask")

    # Tileset sprite
    elif asset_type == "tileset":
        sprite = yy_data.get("spriteId")
        if sprite and sprite.get("name"):
            add_edge(asset_name, sprite["name"], "sprite")

    # Room references
    elif asset_type == "room":
        for layer in _iter_room_layers(yy_data.get("layers", [])):
            for instance in layer.get("instances") or []:
                obj_ref = instance.get("objectId") if isinstance(instance, dict) else None
                if isinstance(obj_ref, dict) and obj_ref.get("name"):
                    add_edge(asset_name, obj_ref["name"], "contains")

            # Background sprite
            bg_sprite = layer.get("spriteId")
            if isinstance(bg_sprite, dict) and bg_sprite.get("name"):
                add_edge(asset_name, bg_sprite["name"], "background")

            tileset = layer.get("tilesetId")
            if isinstance(tileset, dict) and tileset.get("name"):
                add_edge(asset_name, tileset["name"], "tileset")

    # Sequence tracks
    elif asset_type == "sequence":
        for track in yy_data.get("tracks", []):
            _extract_sequence_track_refs(asset_name, track, add_edge)

    # Extension files
    elif asset_type == "extension":
        for ext_file in yy_data.get("files", []):
            # Extensions can contain function definitions
            for func in ext_file.get("functions", []):
                func_name = func.get("name")
                if func_name:
                    add_edge(asset_name, func_name, "defines_function")


def _iter_room_layers(layers: Any):
    """Every layer of a room, including layers nested inside folder layers."""
    if not isinstance(layers, list):
        return
    for layer in layers:
        if isinstance(layer, dict):
            yield layer
            yield from _iter_room_layers(layer.get("layers"))


def _extract_sequence_track_refs(seq_name: str, track: Dict, add_edge):
    """Extract references from sequence tracks."""
    track_type = track.get("$GMSpriteFramesTrack") or track.get("$GMInstanceTrack") or track.get("$GMAudioTrack")

    sprite_id = track.get("spriteId")
    if sprite_id and sprite_id.get("name"):
        add_edge(seq_name, sprite_id["name"], "sprite")

    # Recurse into child tracks
    for child in track.get("tracks", []):
        _extract_sequence_track_refs(seq_name, child, add_edge)


# Each pattern begins with the plain name it looks for. Ignoring case costs the regex engine its fast
# search for that, so it is looked up in the lower-cased text before the pattern is run.
_CODE_REFERENCE_PATTERNS = [
    (cast("re.Match[str]", re.match(r"\w+", pattern)).group().lower(), re.compile(pattern, re.IGNORECASE))
    for patterns in GML_REFERENCE_PATTERNS.values()
    for pattern in patterns
    if re.compile(pattern).groups
]


@FileMemory
def _names_used_in_code(gml_path: str) -> List[str]:
    """Names one code file passes to the functions, or assigns to the variables, that take an asset."""
    content = Path(gml_path).read_text(encoding="utf-8", errors="ignore")
    lowered = content.lower() if content.isascii() else None
    names: Dict[str, None] = {}
    for plain, pattern in _CODE_REFERENCE_PATTERNS:
        if lowered is None or plain in lowered:
            names.update(dict.fromkeys(match.group(1) for match in pattern.finditer(content)))
    return list(names)


def _scan_gml_references(project_root: Path, asset_names: Dict[str, str], add_edge):
    """Scan all GML files for code references to assets."""
    ignored = {".git", "node_modules", ".cursor"}
    gml_files = project_files(project_root, (".gml",), skip=lambda name, _at_root: name in ignored)
    paths = ProjectPaths(project_root)

    for gml_path in gml_files:
        safe_gml_path = paths.resolve(gml_path)
        if safe_gml_path is None:
            continue

        try:
            # Determine the source asset (the file doing the referencing)
            parts = gml_path.split("/")

            # Extract source asset name from path
            source_asset = None
            # Room and instance creation code lives in rooms/<room>/*.gml and belongs to the room.
            if len(parts) >= 2:
                if parts[0] in ("scripts", "objects", "rooms"):
                    source_asset = parts[1]

            if not source_asset:
                continue

            for ref_name in _names_used_in_code(safe_gml_path):
                if ref_name in asset_names:
                    add_edge(source_asset, ref_name, "code_reference")

        except Exception:
            continue


# =============================================================================
# Utility Functions for External Use
# =============================================================================


def room_order(project_root: Path) -> List[str]:
    """Rooms in the order the project runs them; the first is where the game starts."""
    _, yyp_data = _safe_load_yyp(project_root)
    names = []
    for node in (yyp_data or {}).get("RoomOrderNodes", []) or []:
        room = node.get("roomId") if isinstance(node, dict) else None
        if isinstance(room, dict) and isinstance(room.get("name"), str):
            names.append(room["name"])
    return names


def get_project_stats(project_root: Path) -> Dict[str, Any]:
    """Get quick statistics about a project without building full index."""
    _, yyp_data = _safe_load_yyp(project_root)
    if not yyp_data:
        return {"error": "Could not load project file"}

    resources = yyp_data.get("resources", [])
    included_files = yyp_data.get("IncludedFiles", [])
    folders = yyp_data.get("Folders", [])

    # Count by type
    type_counts: Dict[str, int] = {}
    for res in resources:
        path = res.get("id", {}).get("path", "")
        asset_type = _infer_asset_type(path)
        type_counts[asset_type] = type_counts.get(asset_type, 0) + 1

    if included_files:
        type_counts["includedfile"] = len(included_files)

    return {
        "total_resources": len(resources),
        "total_included_files": len(included_files),
        "total_folders": len(folders),
        "counts_by_type": type_counts,
    }
