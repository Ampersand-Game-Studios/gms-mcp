"""Direct, minimal-diff edits to the ``.yyp`` registries.

Everything here changes only the lines that belong to the entries being added or removed:
existing registrations keep their position and the file keeps GameMaker's own layout (see
``gm_json`` and ``gm_order``). That is what makes these operations safe when several agents
or people are editing the same project.

The functions are plain project edits. Callers that need atomicity run them inside a
``GameMakerProjectTransaction`` (the MCP server does this for every mutating tool).
"""

from __future__ import annotations

import copy
import fnmatch
import os
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from . import gm_json
from .exceptions import ValidationError
from .gm_order import (
    FOLDER_ORDERINGS,
    INCLUDED_FILE_ORDERINGS,
    RESOURCE_ORDERINGS,
    insert_ordered,
    matching_orderings,
)
from .path_safety import FileMemory, PlainPaths, project_file_path, project_files, project_relative_path
from .project_validation import ASSET_RESOURCE_TYPES, safe_project_path
from .utils import _read_text_preserving_newlines, find_yyp, load_json_loose, read_project_data, save_json

INCLUDED_PREFIX = "included:"


# ----------------------------------------------------------------------
# Loading / saving
# ----------------------------------------------------------------------
def load_yyp(project_root: str | Path, *, for_writing: bool = True) -> tuple[Path, dict[str, Any]]:
    """The project file and what it holds; without ``for_writing``, that is shared and must not be changed."""
    root = Path(project_root).resolve()
    yyp_path = find_yyp(root)
    data = load_json_loose(yyp_path) if for_writing else read_project_data(yyp_path)
    if not isinstance(data, dict):
        raise ValidationError(
            f"{yyp_path.name} is not valid GameMaker JSON. Run gm_maintenance_validate_json to find the "
            "syntax error (often an unresolved merge conflict) before editing registrations."
        )
    for key in ("resources", "Folders", "IncludedFiles"):
        if key in data and not isinstance(data[key], list):
            raise ValidationError(f"{yyp_path.name}: '{key}' must be an array.")
    plain = PlainPaths(root)
    for entry in data.get("resources", []):
        ref = _resource_ref(entry)
        if ref is not None and not plain.holds(ref["path"]):
            project_relative_path(ref["path"], project_root=root, kind="resource path")
    return yyp_path, data


def _save_yyp(yyp_path: Path, data: dict[str, Any]) -> None:
    save_json(data, str(yyp_path))


def _norm(path: str) -> str:
    """Forward slashes, no surrounding whitespace, no empty or "." segments ("./a//b/" -> "a/b")."""
    return "/".join(part for part in str(path).replace("\\", "/").strip().split("/") if part not in ("", "."))


def _resource_ref(entry: Any) -> dict[str, Any] | None:
    ref = entry.get("id") if isinstance(entry, dict) else None
    return ref if isinstance(ref, dict) and isinstance(ref.get("path"), str) else None


def _resource_path(entry: Any) -> str:
    """Normalised resource path of a registry entry ("" when the entry has none)."""
    return _norm(str((_resource_ref(entry) or {}).get("path", "")))


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _included_key(entry: Any) -> str | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        return None
    return f"{_norm(str(entry.get('filePath', '')))}/{entry['name']}"


def _asset_path_parts(asset_path: str) -> tuple[str, str]:
    """Validate ``<kind>/<name>/<name>.yy`` and return (kind, name)."""
    normalized = _norm(asset_path)
    parts = normalized.split("/")
    if len(parts) != 3 or not parts[2].endswith(".yy") or parts[0] not in ASSET_RESOURCE_TYPES:
        kinds = ", ".join(sorted(ASSET_RESOURCE_TYPES))
        raise ValidationError(
            f"'{asset_path}' is not an asset path. Expected <kind>/<folder>/<name>.yy relative to the folder "
            f"containing the .yyp (for example scripts/my_script/my_script.yy), where <kind> is one of: {kinds}."
        )
    return parts[0], parts[2][: -len(".yy")]


# ----------------------------------------------------------------------
# Resources
# ----------------------------------------------------------------------
def register_assets(project_root: str | Path, asset_paths: Iterable[str]) -> dict[str, Any]:
    """Register existing asset ``.yy`` files in the project.

    Use this after creating an asset by copying another asset's files. The ``.yy`` must
    exist and its logical parent folder must already be registered.
    """
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root)
    resources = data.setdefault("resources", [])
    folders = {_norm(str(f.get("folderPath", ""))) for f in data.get("Folders", []) if isinstance(f, dict)}
    registered: list[str] = []
    unchanged: list[str] = []
    for raw in asset_paths:
        project_relative_path(raw, project_root=root, kind="asset path")
        path = _norm(raw)
        _kind, name = _asset_path_parts(path)
        target = safe_project_path(root, path)
        if target is None or not target.is_file():
            raise ValidationError(
                f"Cannot register '{path}': the file does not exist. Create the asset files first "
                "(gm_create_* tools do both steps), then register."
            )
        asset = load_json_loose(target)
        if not isinstance(asset, dict):
            raise ValidationError(f"Cannot register '{path}': it is not valid GameMaker JSON.")
        if asset.get("name") != name:
            raise ValidationError(
                f"Cannot register '{path}': the file is named '{name}.yy' but its \"name\" is "
                f"'{asset.get('name')}'. A copied asset must have name and %Name changed to match its file."
            )
        parent = _as_dict(asset.get("parent"))
        parent_path = _norm(str(parent.get("path", "")))
        if parent_path != yyp_path.name and parent_path not in folders:
            raise ValidationError(
                f"Cannot register '{path}': its parent folder '{parent_path}' is not in the project. "
                "Create it with gm_create_folder (parents first) or set the asset's parent to an existing "
                "folder; gm_list_assets shows the folders in use."
            )
        # GameMaker names are case-insensitive: "o_Player" and "o_player" are one asset to Igor.
        existing = [
            entry
            for entry in resources
            if str((_resource_ref(entry) or {}).get("name", "")).casefold() == name.casefold()
        ]
        if existing and all(
            _resource_path(entry) == path and (_resource_ref(entry) or {}).get("name") == name for entry in existing
        ):
            unchanged.append(path)
            continue
        if existing:
            taken = ", ".join(
                f"{(_resource_ref(entry) or {}).get('name')!r} at {_resource_path(entry)}" for entry in existing
            )
            raise ValidationError(
                f"Cannot register {name!r}: the name is already registered as {taken} "
                "(GameMaker asset names are case-insensitive)."
            )
        insert_ordered(resources, {"id": {"name": name, "path": path}}, RESOURCE_ORDERINGS)
        registered.append(path)
    if registered:
        _save_yyp(yyp_path, data)
    return {"ok": True, "registered": registered, "already_registered": unchanged, "yyp": yyp_path.name}


def unregister_assets(project_root: str | Path, asset_paths: Iterable[str]) -> dict[str, Any]:
    """Remove registrations (and their asset-browser order entries). Files stay on disk."""
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root)
    wanted = {_norm(path) for path in asset_paths}
    for path in wanted:
        _asset_path_parts(path)
    resources = data.get("resources", [])
    kept = [entry for entry in resources if _norm((_resource_ref(entry) or {}).get("path", "")) not in wanted]
    removed = sorted(
        _resource_path(entry) for entry in resources if _norm((_resource_ref(entry) or {}).get("path", "")) in wanted
    )
    if removed:
        data["resources"] = kept
        _save_yyp(yyp_path, data)
        _drop_resource_order_entries(root, yyp_path, wanted)
    return {
        "ok": True,
        "unregistered": removed,
        "not_registered": sorted(wanted - set(removed)),
        "yyp": yyp_path.name,
    }


def _drop_resource_order_entries(root: Path, yyp_path: Path, paths: set[str]) -> None:
    order_path = yyp_path.with_suffix(".resource_order")
    if not order_path.is_file():
        return
    order = load_json_loose(order_path)
    if not isinstance(order, dict):
        return
    changed = False
    for key, entries in order.items():
        if isinstance(entries, list):
            kept = [e for e in entries if not (isinstance(e, dict) and _norm(str(e.get("path", ""))) in paths)]
            if len(kept) != len(entries):
                order[key] = kept
                changed = True
    if changed:
        save_json(order, str(order_path))


# ----------------------------------------------------------------------
# Folders
# ----------------------------------------------------------------------
def move_asset(project_root: str | Path, asset_path: str, parent_path: str) -> dict[str, Any]:
    """Move an asset to another asset-browser folder (edits only its ``parent``)."""
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root)
    path = _norm(asset_path)
    _asset_path_parts(path)
    target = safe_project_path(root, path)
    asset = load_json_loose(target) if target is not None and target.is_file() else None
    if not isinstance(asset, dict):
        raise ValidationError(f"Cannot move '{path}': the asset file does not exist or is not valid JSON.")
    wanted = _norm(parent_path)
    folder = next(
        (f for f in data.get("Folders", []) if isinstance(f, dict) and _norm(str(f.get("folderPath", ""))) == wanted),
        None,
    )
    if folder is None:
        raise ValidationError(
            f"Cannot move '{path}': folder '{wanted}' is not in the project. Folder paths look like "
            "folders/Parent/Child.yy; create it with gm_create_folder first."
        )
    previous = _as_dict(asset.get("parent"))
    if _norm(str(previous.get("path", ""))) == wanted and previous.get("name") == folder.get("name"):
        return {"ok": True, "moved": False, "asset": path, "parent": wanted, "message": "Already in that folder."}
    asset["parent"] = {"name": folder.get("name"), "path": wanted}
    save_json(asset, str(target))
    return {"ok": True, "moved": True, "asset": path, "parent": wanted, "previous_parent": previous.get("path")}


# ----------------------------------------------------------------------
# Included files
# ----------------------------------------------------------------------
def _split_included(path: str) -> tuple[str, str]:
    normalized = _norm(path)
    if not normalized.startswith("datafiles/") or normalized.endswith("/"):
        raise ValidationError(
            f"'{path}' is not an included file. Included files live under datafiles/, for example "
            "datafiles/data/items/sword.json."
        )
    directory, _, name = normalized.rpartition("/")
    return directory, name


def _included_template(data: dict[str, Any]) -> dict[str, Any]:
    for entry in data.get("IncludedFiles", []):
        if isinstance(entry, dict) and "name" in entry and "filePath" in entry:
            template = copy.deepcopy(entry)
            template.pop("ConfigValues", None)
            return template
    return {
        "$GMIncludedFile": "",
        "%Name": "",
        "CopyToMask": -1,
        "filePath": "",
        "name": "",
        "resourceType": "GMIncludedFile",
        "resourceVersion": "2.0",
    }


def list_included_files(project_root: str | Path, prefix: str = "") -> dict[str, Any]:
    root = Path(project_root).resolve()
    _yyp_path, data = load_yyp(root, for_writing=False)
    wanted = _norm(prefix)
    files = sorted(
        key
        for key in (_included_key(entry) for entry in data.get("IncludedFiles", []))
        if key and (not wanted or key.startswith(wanted))
    )
    return {"ok": True, "count": len(files), "included_files": files}


def add_included_files(
    project_root: str | Path,
    paths: Iterable[str],
    *,
    copy_to_mask: int | None = None,
    progress_callback: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Register files under ``datafiles/``. A directory registers every file below it."""

    def _emit(stage: str, done: int, total: int) -> None:
        if progress_callback is not None:
            progress_callback(stage, done, total)

    _emit("Loading project file (.yyp)", 0, 3)
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root)
    included = data.setdefault("IncludedFiles", [])
    present = {_included_key(entry) for entry in included}
    template = _included_template(data)
    added: list[str] = []
    unchanged: list[str] = []
    expanded: list[str] = []
    _emit("Scanning included file paths", 1, 3)
    for raw in paths:
        normalized = _norm(raw)
        target = safe_project_path(root, normalized)
        if target is None or not normalized.startswith("datafiles"):
            raise ValidationError(f"'{raw}' is not under datafiles/ in this project.")
        if target.is_dir():
            expanded.extend(
                child.relative_to(root).as_posix()
                for child in sorted(target.rglob("*"))
                if child.is_file() and not child.name.startswith(".")
            )
        elif target.is_file():
            expanded.append(normalized)
        else:
            raise ValidationError(
                f"Cannot include '{raw}': the file does not exist. Write the file under datafiles/ first."
            )
    total_files = max(len(expanded), 1)
    for idx, path in enumerate(expanded, start=1):
        directory, name = _split_included(path)
        key = f"{directory}/{name}"
        if key in present:
            unchanged.append(key)
        else:
            entry = copy.deepcopy(template)
            entry["%Name"] = name
            entry["name"] = name
            entry["filePath"] = directory
            if copy_to_mask is not None:
                entry["CopyToMask"] = copy_to_mask
            insert_ordered(included, entry, INCLUDED_FILE_ORDERINGS)
            present.add(key)
            added.append(key)
        if idx == total_files or idx % 50 == 0:
            _emit(f"Registering included files ({idx}/{total_files})", idx, total_files)
    if added:
        _emit(f"Writing {yyp_path.name}", total_files, total_files)
        _save_yyp(yyp_path, data)
    return {"ok": True, "added": added, "already_included": unchanged, "yyp": yyp_path.name}


def remove_included_files(project_root: str | Path, paths: Iterable[str]) -> dict[str, Any]:
    """Unregister included files (a directory path removes everything below it). Files stay on disk."""
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root)
    wanted = [_norm(path) for path in paths]
    included = data.get("IncludedFiles", [])

    def matches(key: str | None) -> bool:
        return key is not None and any(key == path or key.startswith(path + "/") for path in wanted)

    removed = sorted(key for key in (_included_key(entry) for entry in included) if key is not None and matches(key))
    if removed:
        data["IncludedFiles"] = [entry for entry in included if not matches(_included_key(entry))]
        _save_yyp(yyp_path, data)
    return {"ok": True, "removed": removed, "yyp": yyp_path.name}


# ----------------------------------------------------------------------
# Configurations and audio groups
# ----------------------------------------------------------------------
def list_configs(project_root: str | Path) -> dict[str, Any]:
    _yyp_path, data = load_yyp(project_root, for_writing=False)

    def walk(node: Any, prefix: str = "") -> list[str]:
        if not isinstance(node, dict):
            return []
        name = f"{prefix}{node.get('name', '')}"
        names = [name]
        for child in node.get("children", []) or []:
            names.extend(walk(child, name + "/"))
        return names

    return {"ok": True, "configs": walk(data.get("configs", {}))}


def add_config(project_root: str | Path, name: str, parent: str = "Default") -> dict[str, Any]:
    """Add a build configuration under ``parent`` (the root configuration is ``Default``)."""
    yyp_path, data = load_yyp(project_root)
    if not name or any(character in name for character in '/\\"'):
        raise ValidationError("Configuration names cannot be empty or contain slashes or quotes.")

    def find(node: Any, wanted: str) -> dict[str, Any] | None:
        if not isinstance(node, dict):
            return None
        if node.get("name") == wanted:
            return node
        for child in node.get("children", []) or []:
            hit = find(child, wanted)
            if hit is not None:
                return hit
        return None

    configs = data.setdefault("configs", {"children": [], "name": "Default"})
    if find(configs, name) is not None:
        return {"ok": True, "added": False, "config": name, "message": "Configuration already exists."}
    target = find(configs, parent)
    if target is None:
        raise ValidationError(
            f"Parent configuration '{parent}' does not exist. Existing: "
            f"{', '.join(list_configs(project_root)['configs'])}."
        )
    target.setdefault("children", []).append({"children": [], "name": name})
    _save_yyp(yyp_path, data)
    return {"ok": True, "added": True, "config": name, "parent": parent, "yyp": yyp_path.name}


def list_audio_groups(project_root: str | Path) -> dict[str, Any]:
    _yyp_path, data = load_yyp(project_root, for_writing=False)
    groups = [g for g in data.get("AudioGroups", []) if isinstance(g, dict)]
    return {"ok": True, "count": len(groups), "audio_groups": groups}


def add_audio_group(project_root: str | Path, name: str) -> dict[str, Any]:
    """Add an audio group (a copy of the first existing group's settings under a new name)."""
    yyp_path, data = load_yyp(project_root)
    if not name or not name.replace("_", "").isalnum():
        raise ValidationError("Audio group names may contain only letters, digits and underscores.")
    groups = data.setdefault("AudioGroups", [])
    if any(isinstance(group, dict) and group.get("name") == name for group in groups):
        return {"ok": True, "added": False, "audio_group": name, "message": "Audio group already exists."}
    template = next((copy.deepcopy(group) for group in groups if isinstance(group, dict)), None) or {
        "$GMAudioGroup": "v1",
        "%Name": "",
        "exportDir": "",
        "name": "",
        "resourceType": "GMAudioGroup",
        "resourceVersion": "2.0",
        "targets": -1,
    }
    template["name"] = name
    if "%Name" in template:
        template["%Name"] = name
    groups.append(template)
    _save_yyp(yyp_path, data)
    return {"ok": True, "added": True, "audio_group": name, "yyp": yyp_path.name}


# ----------------------------------------------------------------------
# Integrity check
# ----------------------------------------------------------------------
def _read_heading(path: str) -> tuple[Any, str, Any] | tuple[()] | None:
    """An asset's own name and its parent's path and name; () when it is not JSON, None when it is no file."""
    if not os.path.isfile(path):
        return None
    asset = load_json_loose(Path(path))
    if not isinstance(asset, dict):
        return ()
    parent = _as_dict(asset.get("parent"))
    return asset.get("name"), _norm(str(parent.get("path", ""))), parent.get("name")


_HEADINGS = FileMemory(_read_heading)
_HAS_NATIVE_LAYOUT = FileMemory(
    lambda path: gm_json.is_native_layout(_read_text_preserving_newlines(Path(path))), max_files=16
)


def _heading_of(root: Path, path: str, plain: PlainPaths) -> tuple[Any, str, Any] | tuple[()] | None:
    if plain.holds(path):
        return _HEADINGS(f"{root}/{path}")
    target = safe_project_path(root, path)
    return _read_heading(os.fspath(target)) if target is not None else None


def _asset_files_on_disk(root: Path, kind: str) -> list[str]:
    """The ``.yy`` file of each asset folder of one kind: the one named like its folder, or else the first."""
    directory = root / kind
    if not directory.is_dir():
        return []
    held: dict[str, list[str]] = {}
    for relative in project_files(root, (".yy",), below=kind):
        parts = relative.split("/")
        if len(parts) == 3:
            held.setdefault(parts[1], []).append(relative)
    with os.scandir(directory) as entries:
        # The listing above does not enter linked folders.
        for name in [entry.name for entry in entries if entry.is_symlink() and entry.is_dir()]:
            held[name] = [f"{kind}/{name}/{found.name}" for found in sorted((directory / name).glob("*.yy"))]
    chosen = []
    for name in sorted(held):
        named = f"{kind}/{name}/{name}.yy"
        chosen += [named] if named in held[name] else held[name][:1]
    return chosen


def check_registry(
    project_root: str | Path,
    *,
    allow_root_assets: Iterable[str] = (),
    progress_callback: Callable[[str, int, int], None] | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Read-only integrity report for the ``.yyp`` registries.

    Problems are things that break the IDE or Igor; warnings are tolerated by GameMaker
    but usually mean an edit was left half done.
    """
    deadline = (time.monotonic() + float(timeout_seconds)) if timeout_seconds and timeout_seconds > 0 else None

    def _emit(stage: str, done: int, total: int) -> None:
        if progress_callback is not None:
            progress_callback(stage, done, total)

    def _check_deadline(stage: str, done: int = 0, total: int = 0) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            detail = f" ({done}/{total})" if total > 0 else ""
            raise TimeoutError(f"gm_project_check timed out after {int(timeout_seconds or 0)}s during {stage}{detail}.")

    _emit("Loading project file (.yyp)", 0, 6)
    root = Path(project_root).resolve()
    yyp_path, data = load_yyp(root, for_writing=False)
    problems: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    def problem(kind: str, target: str, message: str, fix: str) -> None:
        problems.append({"kind": kind, "target": target, "message": message, "fix": fix})

    def warning(kind: str, target: str, message: str, fix: str) -> None:
        warnings.append({"kind": kind, "target": target, "message": message, "fix": fix})

    allowed_root = list(allow_root_assets)
    _emit("Checking folders", 1, 6)
    folders: dict[str, str] = {}
    for folder in data.get("Folders", []):
        if not isinstance(folder, dict) or not isinstance(folder.get("folderPath"), str):
            problem("malformed_folder", str(folder)[:80], "Folder entry is malformed.", "Remove or repair the entry.")
            continue
        path = _norm(folder["folderPath"])
        if path in folders:
            problem("duplicate_folder", path, "Folder is registered twice.", "Delete one of the two entries.")
        folders[path] = str(folder.get("name", ""))
    for path in folders:
        parent = PurePosixPath(path).parent.as_posix()
        if parent != "folders" and parent + ".yy" not in folders:
            problem(
                "missing_parent_folder",
                path,
                f"Enclosing folder '{parent}.yy' is not registered.",
                "Create the parent with gm_create_folder.",
            )

    plain = PlainPaths(root)
    names: dict[str, str] = {}
    paths: set[str] = set()
    registered_lower: set[str] = set()
    resources_list = data.get("resources", [])
    total_resources = len(resources_list)
    _emit(f"Checking registered resources (0/{total_resources})", 2, 6)
    for idx, entry in enumerate(resources_list, start=1):
        if idx % 100 == 0 or idx == total_resources:
            _check_deadline("resource validation", idx, total_resources)
            _emit(f"Checking registered resources ({idx}/{total_resources})", 2, 6)
        ref = _resource_ref(entry)
        if ref is None or not isinstance(ref.get("name"), str):
            problem("malformed_resource", str(entry)[:80], "Resource entry is malformed.", "Remove or repair it.")
            continue
        name, path = ref["name"], _norm(ref["path"])
        if name.lower() in names or path.lower() in registered_lower:
            problem(
                "duplicate_resource",
                path,
                f"'{name}' is registered more than once.",
                "Run gm_maintenance_dedupe_resources.",
            )
        names[name.lower()] = path
        paths.add(path)
        registered_lower.add(path.lower())
        heading = _heading_of(root, path, plain)
        if heading is None:
            problem(
                "missing_on_disk",
                path,
                "Registered but the .yy file does not exist.",
                "Restore the asset files, or remove the registration with gm_yyp_unregister.",
            )
            continue
        if not heading:
            problem("invalid_json", path, "The .yy file is not valid GameMaker JSON.", "Repair the file.")
            continue
        own_name, parent_path, parent_name = heading
        if own_name != name:
            problem(
                "name_mismatch",
                path,
                f"Registered as '{name}' but the file says '{own_name}'.",
                "Make name and %Name in the .yy match the file name.",
            )
        if parent_path == yyp_path.name:
            if not any(fnmatch.fnmatch(name, pattern) for pattern in allowed_root):
                warning(
                    "root_asset",
                    path,
                    "Asset sits at the project root instead of in an asset-browser folder.",
                    "Move it with gm_asset_move.",
                )
        elif parent_path not in folders:
            problem(
                "unregistered_parent",
                path,
                f"Parent folder '{parent_path}' is not registered.",
                "Create the folder with gm_create_folder or move the asset with gm_asset_move.",
            )
        elif parent_name != folders[parent_path]:
            warning(
                "parent_name_mismatch",
                path,
                f"parent.name is '{parent_name}' but the folder is called '{folders[parent_path]}'.",
                "Run gm_asset_move with the same folder to rewrite the parent reference.",
            )

    _emit("Scanning disk for unregistered assets", 3, 6)
    for kind in sorted(ASSET_RESOURCE_TYPES):
        _check_deadline(f"scanning {kind}")
        for relative in _asset_files_on_disk(root, kind):
            if relative.lower() not in registered_lower:
                problem(
                    "unregistered_on_disk",
                    relative,
                    "Asset exists on disk but is not registered, so GameMaker ignores it.",
                    "Register it with gm_yyp_register, or delete the folder if it is a leftover.",
                )

    _emit("Checking included files", 4, 6)
    datafiles = project_files(root, below="datafiles") if (root / "datafiles").is_dir() else []
    on_disk = frozenset(datafiles)
    included_seen: set[str] = set()
    included_entries = data.get("IncludedFiles", [])
    for idx, entry in enumerate(included_entries, start=1):
        if idx % 200 == 0:
            _check_deadline("included-file validation", idx, len(included_entries))
        key = _included_key(entry)
        if key is None:
            problem("malformed_included_file", str(entry)[:80], "Included-file entry is malformed.", "Repair it.")
            continue
        if key.lower() in included_seen:
            problem("duplicate_included_file", key, "Included file is registered twice.", "Delete one entry.")
        included_seen.add(key.lower())
        if key in on_disk and plain.holds(key):
            continue
        target = safe_project_path(root, key)
        if target is None or not target.is_file():
            problem(
                "included_file_missing",
                key,
                "Registered included file does not exist on disk.",
                "Restore the file or remove it with gm_included_file_remove.",
            )
    for scanned, relative in enumerate(datafiles, start=1):
        if scanned % 250 == 0:
            _check_deadline("datafiles scan", scanned, 0)
            _emit(f"Scanning datafiles ({scanned} entries checked)", 4, 6)
        if not relative.rpartition("/")[2].startswith(".") and relative.lower() not in included_seen:
            warning(
                "included_file_unregistered",
                relative,
                "File under datafiles/ is not registered, so it is not shipped with the game.",
                "Register it with gm_included_file_add.",
            )

    _emit("Checking registry ordering and layout", 5, 6)
    _check_deadline("ordering and layout check")

    ordering: dict[str, str | None] = {}
    ambiguous_ordering: dict[str, list[str]] = {}
    for label, entries, candidates in (
        ("resources", [e for e in data.get("resources", []) if _resource_ref(e)], RESOURCE_ORDERINGS),
        (
            "Folders",
            [f for f in data.get("Folders", []) if isinstance(f, dict) and "folderPath" in f],
            FOLDER_ORDERINGS,
        ),
        (
            "IncludedFiles",
            [e for e in data.get("IncludedFiles", []) if _included_key(e)],
            INCLUDED_FILE_ORDERINGS,
        ),
    ):
        matches = matching_orderings(entries, candidates)
        rule = matches[0] if matches else None
        ordering[label] = rule[0] if rule else None
        if len(matches) > 1:
            # Short lists satisfy several rules; the report must not claim one of them.
            ambiguous_ordering[label] = [match[0] for match in matches]
        if rule is None and len(entries) > 1:
            _label, field, key = candidates[0]
            first = next(
                (field(b) for a, b in zip(entries, entries[1:]) if key(field(a)) > key(field(b))),
                "",
            )
            warning(
                "unordered",
                label,
                f"{label} is not in GameMaker's order (first entry out of place: {first}). Igor's project "
                "loader in runtime 2026 can crash on a mis-ordered list.",
                "Run gm_yyp_normalize_order to restore the IDE's ordering.",
            )

    native = _HAS_NATIVE_LAYOUT(yyp_path)
    if not native:
        warning(
            "non_native_layout",
            yyp_path.name,
            "The .yyp is not in GameMaker's own layout, so every tool that rewrites it produces a full-file diff.",
            "Open and save the project in the GameMaker IDE, or run gm_yyp_normalize_order.",
        )

    return {
        "ok": not problems,
        "yyp": yyp_path.name,
        "problem_count": len(problems),
        "warning_count": len(warnings),
        "problems": problems,
        "warnings": warnings,
        "ordering": ordering,
        "ordering_ambiguous": ambiguous_ordering,
        "native_layout": native,
        "counts": {
            "resources": len(data.get("resources", [])),
            "folders": len(folders),
            "included_files": len(data.get("IncludedFiles", [])),
        },
    }


def normalize_order(project_root: str | Path) -> dict[str, Any]:
    """Re-sort the three registries into the GameMaker 2026 IDE order and native layout.

    This rewrites many lines once; use it to repair a file a different tool reordered.
    """
    from .gm_order import ide_2026_key

    yyp_path, data = load_yyp(project_root)
    before = _read_text_preserving_newlines(yyp_path)
    if isinstance(data.get("resources"), list):
        data["resources"].sort(key=lambda e: ide_2026_key(_norm((_resource_ref(e) or {}).get("path", ""))))
    if isinstance(data.get("Folders"), list):
        data["Folders"].sort(
            key=lambda f: ide_2026_key(_norm(str(f.get("folderPath", "")))) if isinstance(f, dict) else ide_2026_key("")
        )
    if isinstance(data.get("IncludedFiles"), list):
        data["IncludedFiles"].sort(key=lambda e: ide_2026_key(_included_key(e) or ""))
    from .utils import atomic_write_text

    layout = gm_json.detect_layout(before) or gm_json.Layout(newline=gm_json.detect_newline(before))
    after = gm_json.dumps(data, layout)
    if after != before:
        atomic_write_text(yyp_path, after)
    changed = sum(1 for a, b in zip(before.splitlines(), after.splitlines()) if a != b) + abs(
        len(before.splitlines()) - len(after.splitlines())
    )
    return {"ok": True, "changed": after != before, "changed_lines": changed, "yyp": yyp_path.name}


# ----------------------------------------------------------------------
# "Base revision plus named registrations" (isolated builds and partial commits)
# ----------------------------------------------------------------------
TEXTURE_GROUP_PREFIX = "texturegroup:"
AUDIO_GROUP_PREFIX = "audiogroup:"
CONFIG_PREFIX = "config:"
_GROUP_LISTS = {TEXTURE_GROUP_PREFIX: "TextureGroups", AUDIO_GROUP_PREFIX: "AudioGroups"}
_GROUP_REFERENCE_FIELDS = {"textureGroupId": TEXTURE_GROUP_PREFIX, "audioGroupId": AUDIO_GROUP_PREFIX}


def _group_name(entry: Any) -> str | None:
    return entry["name"] if isinstance(entry, dict) and isinstance(entry.get("name"), str) else None


def _room_node_path(node: Any) -> str:
    room = node.get("roomId") if isinstance(node, dict) else None
    return _norm(str(room.get("path", ""))) if isinstance(room, dict) else ""


def _room_node_name(node: Any) -> str:
    room = node.get("roomId") if isinstance(node, dict) else None
    return str(room.get("name", "")) if isinstance(room, dict) else ""


def _insert_like_work(base_list: list, item: Any, work_list: list, ident: Any) -> None:
    """Insert ``item`` into ``base_list`` next to the neighbours it has in ``work_list``.

    Used for lists whose order means something (room order, group lists): the new entry goes
    right after the nearest preceding working-copy entry that the base also has, or before the
    nearest following one, or at the end.
    """
    key = ident(item)
    base_keys = [ident(entry) for entry in base_list]
    work_keys = [ident(entry) for entry in work_list]
    position = work_keys.index(key) if key in work_keys else len(work_keys)
    for neighbour in reversed(work_keys[:position]):
        if neighbour in base_keys:
            base_list.insert(base_keys.index(neighbour) + 1, item)
            return
    for neighbour in work_keys[position + 1 :]:
        if neighbour in base_keys:
            base_list.insert(base_keys.index(neighbour), item)
            return
    base_list.append(item)


def _config_chain(tree: Any, name: str) -> list[dict[str, Any]] | None:
    """Nodes from the root config down to ``name`` in a ``configs`` tree (None when absent)."""
    if not isinstance(tree, dict):
        return None
    if tree.get("name") == name:
        return [tree]
    for child in tree.get("children", []) if isinstance(tree.get("children"), list) else []:
        chain = _config_chain(child, name)
        if chain is not None:
            return [tree, *chain]
    return None


def _compose_config(base: dict[str, Any], work: dict[str, Any], name: str) -> None:
    base_tree = base.get("configs")
    work_chain = _config_chain(work.get("configs"), name)
    base_chain = _config_chain(base_tree, name)
    if work_chain is None:
        if base_chain is not None and len(base_chain) > 1:
            parent = base_chain[-2]
            parent["children"] = [child for child in parent.get("children", []) if child is not base_chain[-1]]
        return
    if base_chain is not None or not isinstance(base_tree, dict) or base_tree.get("name") != work_chain[0].get("name"):
        return
    node = base_tree
    for wanted in work_chain[1:]:
        children = node.setdefault("children", [])
        existing = next((c for c in children if isinstance(c, dict) and c.get("name") == wanted.get("name")), None)
        if existing is None:
            existing = {**copy.deepcopy(wanted), "children": []}
            children.append(existing)
        node = existing


def compose_yyp(base_text: str, working_text: str, entries: Iterable[str]) -> str:
    """Return ``base_text`` with only the named registrations taken from ``working_text``.

    ``entries`` are asset paths (``scripts/foo/foo.yy``), folder paths (``folders/A/B.yy``),
    included files (``included:datafiles/data/foo.json``), texture and audio groups
    (``texturegroup:Name``, ``audiogroup:Name``) and configs (``config:Name``). An entry present
    in the working copy is added or replaced; an entry absent from it is removed. A room's entry
    also carries its room-order node: a new room joins the order next to its working-copy
    neighbours, a deleted or renamed one leaves no dangling node. Everything else in the result
    is exactly the base revision, so other people's uncommitted registrations never leak into a
    build or a commit. ``derive_yyp_entries`` adds the group and config entries a staged asset
    needs; check the result with ``validate_yyp_text``.
    """
    base = gm_json.loads(base_text)
    work = gm_json.loads(working_text)
    if not isinstance(base, dict) or not isinstance(work, dict):
        raise ValidationError("Both project files must be GameMaker JSON objects.")
    base_resources = base.setdefault("resources", [])
    base_folders = base.setdefault("Folders", [])
    base_included = base.setdefault("IncludedFiles", [])
    work_resources = {_resource_path(e): e for e in work.get("resources", []) if _resource_ref(e)}
    work_folders = {_norm(str(f.get("folderPath", ""))): f for f in work.get("Folders", []) if isinstance(f, dict)}
    work_included = {key: e for e in work.get("IncludedFiles", []) if (key := _included_key(e))}
    staged_rooms: list[str] = []

    for raw in entries:
        entry = str(raw).strip()
        if not entry:
            continue
        if entry.startswith(INCLUDED_PREFIX):
            key = _norm(entry[len(INCLUDED_PREFIX) :])
            base_included[:] = [e for e in base_included if _included_key(e) != key]
            if key in work_included:
                insert_ordered(base_included, copy.deepcopy(work_included[key]), INCLUDED_FILE_ORDERINGS)
        elif prefix := next((p for p in _GROUP_LISTS if entry.startswith(p)), None):
            field = _GROUP_LISTS[prefix]
            name = entry[len(prefix) :].strip()
            work_groups = (
                [g for g in work.get(field, []) if _group_name(g)] if isinstance(work.get(field), list) else []
            )
            wanted = next((g for g in work_groups if _group_name(g) == name), None)
            groups = base.setdefault(field, [])
            if not isinstance(groups, list):
                raise ValidationError(f"The committed project file's {field} is not an array.")
            index = next((i for i, g in enumerate(groups) if _group_name(g) == name), None)
            if wanted is None:
                if index is not None:
                    del groups[index]
            elif index is not None:
                groups[index] = copy.deepcopy(wanted)
            else:
                _insert_like_work(groups, copy.deepcopy(wanted), work_groups, _group_name)
        elif entry.startswith(CONFIG_PREFIX):
            _compose_config(base, work, entry[len(CONFIG_PREFIX) :].strip())
        elif _norm(entry).startswith("folders/"):
            key = _norm(entry)
            base_folders[:] = [f for f in base_folders if _norm(str(f.get("folderPath", ""))) != key]
            if key in work_folders:
                insert_ordered(base_folders, copy.deepcopy(work_folders[key]), FOLDER_ORDERINGS)
        else:
            key = _norm(entry)
            kind, _name = _asset_path_parts(key)
            name = PurePosixPath(key).stem
            base_resources[:] = [
                e
                for e in base_resources
                if _norm((_resource_ref(e) or {}).get("path", "")) != key
                and (_resource_ref(e) or {}).get("name") != name
            ]
            if key in work_resources:
                insert_ordered(base_resources, copy.deepcopy(work_resources[key]), RESOURCE_ORDERINGS)
            if kind == "rooms":
                staged_rooms.append(key)

    if staged_rooms:
        _compose_room_order(base, work, staged_rooms, set(work_resources))

    layout = gm_json.detect_layout(base_text)
    if layout is None:
        layout = gm_json.detect_layout(working_text) or gm_json.Layout(newline=gm_json.detect_newline(base_text))
    return gm_json.dumps(base, layout)


def _compose_room_order(base: dict[str, Any], work: dict[str, Any], rooms: list[str], work_paths: set[str]) -> None:
    order = base.get("RoomOrderNodes")
    raw_work_order = work.get("RoomOrderNodes")
    work_order: list[Any] = raw_work_order if isinstance(raw_work_order, list) else []
    if order is None and not work_order:
        return
    if not isinstance(order, list):
        order = base["RoomOrderNodes"] = []
    for key in rooms:
        name = PurePosixPath(key).stem
        present = key in work_paths
        # A deleted room leaves the order; a renamed one leaves its old node behind (same name, old path).
        order[:] = [
            node
            for node in order
            if not (
                (_room_node_path(node) == key and not present)
                or (_room_node_name(node) == name and _room_node_path(node) != key)
            )
        ]
        if present and not any(_room_node_path(node) == key for node in order):
            node = next((n for n in work_order if _room_node_path(n) == key), None)
            if node is not None:
                _insert_like_work(order, copy.deepcopy(node), work_order, _room_node_path)


def validate_yyp_text(text: str) -> list[str]:
    """Structural problems in project-file text (no disk access): what a composed .yyp must not have.

    Checks duplicate registrations, folders without their enclosing folder, room-order nodes that
    name no registered room, duplicate groups, group parents that do not exist and duplicate
    config names. Returns readable problem strings (empty when the file is consistent).
    """
    try:
        data = gm_json.loads(text)
    except ValueError as exc:
        return [f"The project file is not valid JSON: {exc}"]
    if not isinstance(data, dict):
        return ["The project file is not a JSON object."]
    problems: list[str] = []
    for key in ("resources", "Folders", "IncludedFiles", "RoomOrderNodes", "TextureGroups", "AudioGroups"):
        if key in data and not isinstance(data[key], list):
            problems.append(f"'{key}' must be an array.")
    if problems:
        return problems

    names: set[str] = set()
    paths: set[str] = set()
    for entry in data.get("resources", []):
        ref = _resource_ref(entry)
        if ref is None or not isinstance(ref.get("name"), str):
            problems.append(f"Malformed resource entry: {str(entry)[:80]}")
            continue
        name, path = ref["name"].casefold(), _norm(ref["path"]).casefold()
        if name in names:
            problems.append(f"Resource '{ref['name']}' is registered more than once.")
        if path in paths:
            problems.append(f"Resource path '{_norm(ref['path'])}' is registered more than once.")
        names.add(name)
        paths.add(path)

    folders = [_norm(str(f.get("folderPath", ""))) for f in data.get("Folders", []) if isinstance(f, dict)]
    folder_set = set(folders)
    if len(folder_set) != len(folders):
        problems.extend(
            f"Folder '{f}' is registered more than once." for f in sorted({f for f in folders if folders.count(f) > 1})
        )
    for folder in sorted(folder_set):
        parent = PurePosixPath(folder).parent.as_posix()
        if parent != "folders" and parent + ".yy" not in folder_set:
            problems.append(f"Folder '{folder}' has no enclosing folder '{parent}.yy'.")

    included = [key for e in data.get("IncludedFiles", []) if (key := _included_key(e))]
    problems.extend(
        f"Included file '{key}' is registered more than once."
        for key in sorted({k for k in included if included.count(k) > 1})
    )

    seen_rooms: set[str] = set()
    for node in data.get("RoomOrderNodes", []):
        path = _room_node_path(node)
        if path.casefold() not in paths:
            problems.append(f"The room order names '{path or str(node)[:80]}', which is not a registered room.")
        if path.casefold() in seen_rooms:
            problems.append(f"Room '{path}' appears in the room order more than once.")
        seen_rooms.add(path.casefold())

    for field in ("TextureGroups", "AudioGroups"):
        group_names = [_group_name(g) for g in data.get(field, [])]
        known = {name for name in group_names if name}
        problems.extend(
            f"{field} lists '{name}' more than once." for name in sorted({n for n in known if group_names.count(n) > 1})
        )
        for group in data.get(field, []):
            parent = group.get("groupParent") if isinstance(group, dict) else None
            if isinstance(parent, dict) and parent.get("name") not in known:
                problems.append(
                    f"{field} entry '{_group_name(group)}' has a missing parent group '{parent.get('name')}'."
                )

    config_names: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            config_names.append(str(node.get("name")))
            for child in node.get("children", []) if isinstance(node.get("children"), list) else []:
                walk(child)

    walk(data.get("configs"))
    problems.extend(
        f"Config '{name}' appears more than once."
        for name in sorted({n for n in config_names if config_names.count(n) > 1})
    )
    return problems


def _referenced_groups(value: Any) -> set[str]:
    """``texturegroup:Name`` / ``audiogroup:Name`` for every group reference anywhere in an asset."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            prefix = _GROUP_REFERENCE_FIELDS.get(key)
            if prefix and isinstance(item, dict) and isinstance(item.get("name"), str):
                found.add(prefix + item["name"])
            found |= _referenced_groups(item)
    elif isinstance(value, list):
        for item in value:
            found |= _referenced_groups(item)
    return found


def _referenced_configs(value: Any) -> set[str]:
    """Config names an asset carries per-config values for (``ConfigValues`` keys, at any depth)."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "ConfigValues" and isinstance(item, dict):
                found |= {str(name) for name in item}
            found |= _referenced_configs(item)
    elif isinstance(value, list):
        for item in value:
            found |= _referenced_configs(item)
    return found


def derive_yyp_entries(
    project_root: str | Path, base_text: str, working_text: str, changed_paths: Iterable[str]
) -> list[str]:
    """Work out which registrations belong to a set of changed project-relative paths.

    ``working_text`` is the working project file, passed in so the caller derives and composes
    from the same read of it.

    Used when the caller isolates "these files" without spelling out registrations: every
    asset whose folder is touched, every touched included file, and anything those assets need
    that the base revision does not have yet: asset-browser folders, texture and audio groups
    (with their parent groups) and configs.
    """
    root = Path(project_root).resolve()
    work = gm_json.loads(working_text)
    base = gm_json.loads(base_text)
    base_folders = {_norm(str(f.get("folderPath", ""))) for f in base.get("Folders", []) if isinstance(f, dict)}
    work_folders = {_norm(str(f.get("folderPath", ""))) for f in work.get("Folders", []) if isinstance(f, dict)}
    work_resources = {_resource_path(e) for e in work.get("resources", []) if _resource_ref(e)}
    base_resources = {_resource_path(e) for e in base.get("resources", []) if _resource_ref(e)}
    work_included = {key for e in work.get("IncludedFiles", []) if (key := _included_key(e))}
    base_included = {key for e in base.get("IncludedFiles", []) if (key := _included_key(e))}

    def groups(data: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for prefix, field in _GROUP_LISTS.items():
            for group in data.get(field, []) if isinstance(data.get(field), list) else []:
                if name := _group_name(group):
                    found[prefix + name] = group
        return found

    work_groups, base_groups = groups(work), groups(base)
    entries: list[str] = []

    def add(entry: str) -> None:
        if entry not in entries:
            entries.append(entry)

    def add_folder_chain(folder_path: str) -> None:
        chain: list[str] = []
        current = PurePosixPath(folder_path)
        while current.as_posix() not in ("folders", "."):
            candidate = current.as_posix() if current.suffix == ".yy" else current.as_posix() + ".yy"
            if candidate in work_folders and candidate not in base_folders:
                chain.append(candidate)
            current = current.parent
        for candidate in reversed(chain):
            add(candidate)

    def add_group_chain(group_entry: str) -> None:
        chain: list[str] = []
        current: str | None = group_entry
        while current and current in work_groups and current not in base_groups and current not in chain:
            chain.append(current)
            parent = work_groups[current].get("groupParent") if isinstance(work_groups[current], dict) else None
            prefix = current.split(":", 1)[0] + ":"
            current = (
                prefix + parent["name"] if isinstance(parent, dict) and isinstance(parent.get("name"), str) else None
            )
        for candidate in reversed(chain):
            add(candidate)

    for raw in changed_paths:
        path = _norm(raw)
        parts = path.split("/")
        if parts[0] in ASSET_RESOURCE_TYPES and len(parts) >= 2:
            prefix = f"{parts[0]}/{parts[1]}/"
            candidates = sorted(p for p in work_resources | base_resources if p.startswith(prefix))
            for candidate in candidates:
                add(candidate)
                target = project_relative_path(candidate, project_root=root, kind="resource path")
                asset = load_json_loose(project_file_path(candidate, project_root=root)) if target.exists() else None
                if not isinstance(asset, dict) or candidate not in work_resources:
                    continue
                parent = _as_dict(asset.get("parent"))
                parent_path = _norm(str(parent.get("path", "")))
                if parent_path.startswith("folders/"):
                    add_folder_chain(parent_path)
                for group_entry in sorted(_referenced_groups(asset)):
                    add_group_chain(group_entry)
                for config in sorted(_referenced_configs(asset)):
                    if _config_chain(work.get("configs"), config) and not _config_chain(base.get("configs"), config):
                        add(CONFIG_PREFIX + config)
        elif parts[0] == "datafiles":
            for key in sorted(work_included | base_included):
                if key == path or key.startswith(path + "/"):
                    add(INCLUDED_PREFIX + key)
        elif parts[0] == "folders":
            add(path)
    return entries
