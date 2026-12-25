"""Read-only validation of modern GameMaker's project and embedded resource graph.

References are traversed recursively, including configuration overrides and nested
sequence tracks. Embedded identities (frames, properties and room items) are not
project resources, even though GameMaker uses the same name/path wire format.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .exceptions import AssetNotFoundError, GMSError, ValidationError
from .path_safety import (
    FileMemory,
    _plain_descendant,
    current_project_view,
    file_identity,
    identity_is_settled,
    listed_plain_files,
    project_files,
)
from .utils import find_yyp, load_json_loose, read_project_data, strip_trailing_commas


ASSET_RESOURCE_TYPES = {
    "scripts": "GMScript",
    "objects": "GMObject",
    "sprites": "GMSprite",
    "rooms": "GMRoom",
    "fonts": "GMFont",
    "shaders": "GMShader",
    "animcurves": "GMAnimCurve",
    "sounds": "GMSound",
    "paths": "GMPath",
    "tilesets": "GMTileSet",
    "timelines": "GMTimeline",
    "sequences": "GMSequence",
    "notes": "GMNotes",
    "extensions": "GMExtension",
    "particles": "GMParticleSystem",
}
REFERENCE_TYPES = {
    "spriteId": "GMSprite",
    "spriteMaskId": "GMSprite",
    "parentObjectId": "GMObject",
    "collisionObjectId": "GMObject",
    "objectId": "GMObject",
    "parentRoom": "GMRoom",
    "roomId": "GMRoom",
    "sequenceId": "GMSequence",
    "tilesetId": "GMTileSet",
    "tileSetId": "GMTileSet",
    "pathId": "GMPath",
    "soundId": "GMSound",
    "fontId": "GMFont",
    "animCurveId": "GMAnimCurve",
    "animationCurveId": "GMAnimCurve",
    "eventStubScript": "GMScript",
    "particleSystemId": "GMParticleSystem",
    "textureGroupId": "GMTextureGroup",
    "audioGroupId": "GMAudioGroup",
    "groupParent": "GMTextureGroup",
    "propertyId": "GMObject",
    "instanceId": "GMRoom",
    "inheritedItemId": "GMRoom",
}
# Keys whose value is looked at even when it is a plain value rather than an object or a list.
_CHECKED_VALUE_KEYS = frozenset({*REFERENCE_TYPES, "Id", "parent"})
TRACK_REFERENCE_TYPES = {
    "GMSpriteTrack": "GMSprite",
    "GMSpriteFramesTrack": "GMSprite",
    "GMObjectTrack": "GMObject",
    "GMSequenceTrack": "GMSequence",
    "GMAudioTrack": "GMSound",
    "GMParticleTrack": "GMParticleSystem",
}
ROOM_LAYER_TYPES = {
    "GMRInstanceLayer",
    "GMRBackgroundLayer",
    "GMRAssetLayer",
    "GMRTileLayer",
    "GMRPathLayer",
    "GMREffectLayer",
    "GMRLayer",
    "GMRFolderLayer",
}
# Explicit packaged-file fields, not arbitrary strings or original import paths.
# Native extension .ext containers and optionsFile are metadata/generated outputs.
ASSET_FILE_FIELDS = {
    "GMSound": {"soundFile": frozenset({".wav", ".ogg", ".mp3"})},
    "GMFont": {"TTFName": frozenset({".ttf", ".otf"}), "texture": frozenset({".png"})},
    "GMExtension": {"helpfile": None},
}
_IGNORED = {".git", ".gms_mcp", ".gms-mcp", "output", "__pycache__", ".pytest_cache"}


_PREEXISTING_ERROR_SAMPLE = 10
_ARRAY_INDEX = re.compile(r"\[\d+\]")


@dataclass
class ProjectValidationResult:
    success: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    yyp: str | None = None
    # Errors that were already present before the mutation being validated.
    # They never block a commit; they are reported so the project can be repaired.
    preexisting_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        preexisting = data.pop("preexisting_errors")
        if preexisting:
            # A long-lived project can carry dozens of old findings. Agents need
            # to know they exist, not to re-read all of them after every edit.
            data["preexisting_error_count"] = len(preexisting)
            data["preexisting_errors"] = preexisting[:_PREEXISTING_ERROR_SAMPLE]
            if len(preexisting) > _PREEXISTING_ERROR_SAMPLE:
                data["preexisting_errors_truncated"] = True
        return data


_ASSET_LOCATION = re.compile(r"^(?P<path>[^/:]+/[^/:]+/[^/:]+?\.yy)(?=[.\[:])")
_QUOTED_ASSET_PATH = re.compile(r"'(?P<path>[^/':]+/[^/':]+/[^/':]+?\.yy)'")
_UNREADABLE_ASSET = "missing file or invalid resource JSON"


def _validation_error_key(error: str) -> str:
    """Compare findings independent of array positions shifted by an insertion."""
    return _ARRAY_INDEX.sub("[]", error)


def _asset_paths_in(error: str) -> set[str]:
    paths = {match.group("path") for match in _QUOTED_ASSET_PATH.finditer(error)}
    location = _ASSET_LOCATION.match(error)
    if location:
        paths.add(location.group("path"))
    return paths


def _with_resource_identity(error: str, current: str, original: str) -> str:
    """Re-express an error about ``current`` as the same error about ``original``."""
    rewritten = error.replace(current, original)
    current_name, original_name = PurePosixPath(current).stem, PurePosixPath(original).stem
    return re.sub(rf"(?<!\w){re.escape(current_name)}(?!\w)", original_name, rewritten)


def errors_introduced_by_mutation(before: list[str], after: list[str]) -> tuple[list[str], list[str]]:
    """Split post-mutation errors into (introduced, preexisting) against a baseline.

    Findings are matched by resource identity, not only by text: an asset that
    was renamed (its path vanished) or duplicated (a new path appeared) keeps
    the findings it already had, so moving a broken asset is not reported as
    breaking it. Matching is per finding, so any new kind of error still counts.
    An asset whose own file is missing or unreadable has no content a rename or
    copy could carry, so that finding is always matched by text alone.
    """
    remaining = Counter(_validation_error_key(error) for error in before)
    baseline_keys = set(remaining)
    before_paths = set().union(*(_asset_paths_in(error) for error in before)) if before else set()
    after_paths = set().union(*(_asset_paths_in(error) for error in after)) if after else set()
    appeared = after_paths - before_paths
    vanished = before_paths - after_paths

    introduced: list[str] = []
    preexisting: list[str] = []
    for error in after:
        key = _validation_error_key(error)
        if remaining[key] > 0:
            remaining[key] -= 1
            preexisting.append(error)
            continue
        matched = False
        identity_paths = set() if error.endswith(f": {_UNREADABLE_ASSET}") else _asset_paths_in(error)
        for current in sorted(identity_paths & appeared):
            directory = current.split("/", 1)[0] + "/"
            for original in sorted(path for path in before_paths if path.startswith(directory)):
                candidate = _validation_error_key(_with_resource_identity(error, current, original))
                if original in vanished and remaining[candidate] > 0:
                    remaining[candidate] -= 1  # renamed: the finding moved with the asset
                    matched = True
                elif original not in vanished and candidate in baseline_keys:
                    matched = True  # duplicated: the copy carries the source's existing finding
                if matched:
                    break
            if matched:
                break
        (preexisting if matched else introduced).append(error)
    return introduced, preexisting


def safe_project_path(
    root: Path, value: Any, *, resolved_root: Path | None = None, plain_directories: set[str] | None = None
) -> Path | None:
    """Reject ambiguous and escaping paths before any filesystem read."""
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    normalized = value.replace("\\", "/")
    parts = normalized.split("/")
    # A colon or a leading slash is also what every Windows drive and network share needs.
    if ":" in normalized or not {"", ".", ".."}.isdisjoint(parts):
        return None
    target = root.joinpath(*parts)
    try:
        base = resolved_root if resolved_root is not None else root.resolve()
        if _plain_descendant(os.fspath(base), normalized, plain_directories) is not None:
            return target
        if not target.resolve().is_relative_to(base):
            return None
    except (OSError, ValueError):
        return None
    return target


def _similar_registered_names(resources: list[Any], name: str, expected_type: str) -> str:
    """Name the registered assets of the type an unknown name was probably meant to be.

    Asset names are case-sensitive, so "room1" does not find "Room1"; a small project lists them all.
    """
    import difflib

    names = sorted(
        entry["id"]["name"]
        for entry in resources
        if isinstance(entry, dict)
        and isinstance(entry.get("id"), dict)
        and isinstance(entry["id"].get("name"), str)
        and ASSET_RESOURCE_TYPES.get(str(entry["id"].get("path", "")).replace("\\", "/").split("/")[0]) == expected_type
    )
    close = [candidate for candidate in names if candidate.lower() == name.lower()]
    close += [
        candidate for candidate in difflib.get_close_matches(name, names, n=3, cutoff=0.6) if candidate not in close
    ]
    if close:
        return ". Did you mean " + " or ".join(f"'{candidate}'" for candidate in close[:3]) + "?"
    if not names:
        return f". The project has no {expected_type} assets."
    if len(names) <= 10:
        return ". Registered: " + ", ".join(names) + "."
    return ""


@FileMemory
def _declared_identity(asset_file: str) -> dict[str, Any] | None:
    """The members of a .yy file that say which asset it is, or None when it is not one."""
    data = load_json_loose(Path(asset_file), for_writing=False)
    if not isinstance(data, dict):
        return None
    return {key: data[key] for key in ("resourceType", "name", "%Name") if key in data}


def resolve_asset_reference(project_root: str | Path, name: str, expected_type: str) -> dict[str, str]:
    """Resolve the registered spelling/path rather than guessing a disk slug."""
    root = Path(project_root).resolve()
    from .path_safety import validate_resource_name

    name = validate_resource_name(name, "reference")
    yyp_path = find_yyp(root)
    if safe_project_path(root, yyp_path.name) is None:
        raise ValidationError("Unsafe project file path")
    project = read_project_data(yyp_path)
    if not isinstance(project, dict) or not isinstance(project.get("resources", []), list):
        raise ValidationError("Malformed project resources")
    matches = [
        entry["id"]
        for entry in project.get("resources", [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), dict) and entry["id"].get("name") == name
    ]
    if not matches:
        raise AssetNotFoundError(
            f"Reference '{name}' is not a registered {expected_type}"
            + _similar_registered_names(project.get("resources", []), name, expected_type)
        )
    if len(matches) != 1:
        raise ValidationError(f"Reference '{name}' must identify exactly one registered {expected_type}")
    reference = matches[0]
    path = safe_project_path(root, reference.get("path"))
    if path is None or not isinstance(reference.get("path"), str):
        raise ValidationError(f"Reference '{name}' has an unsafe or malformed path")
    data = _declared_identity(path) if path.is_file() else None
    parts = reference["path"].replace("\\", "/").split("/")
    if (
        len(parts) != 3
        or ASSET_RESOURCE_TYPES.get(parts[0]) != expected_type
        or parts[-1] != f"{name}.yy"
        or not isinstance(data, dict)
        or data.get("resourceType") != expected_type
        or data.get("name") != name
        or data.get("%Name", name) != name
    ):
        raise ValidationError(f"Reference '{name}' is missing, unsafe, or not a {expected_type}")
    return {"name": name, "path": reference["path"].replace("\\", "/")}


def resolve_parent_reference(project_root: str | Path, parent_path: str) -> dict[str, str]:
    """Resolve the logical parent's registered identity, not its filename stem."""
    root = Path(project_root).resolve()
    path = parent_path.replace("\\", "/")
    if safe_project_path(root, path) is None:
        raise ValidationError(f"Unsafe parent folder path: {parent_path}")
    yyp = find_yyp(root)
    if safe_project_path(root, yyp.name) is None:
        raise ValidationError("Unsafe project file path")
    if path == yyp.name:
        return {"name": yyp.stem, "path": path}
    project = read_project_data(yyp)
    if not isinstance(project, dict):
        raise ValidationError("Malformed project")
    folders = project.get("Folders", project.get("folders", []))
    if not isinstance(folders, list):
        raise ValidationError("Project Folders must be an array")
    matches = [
        folder
        for folder in folders
        if isinstance(folder, dict) and str(folder.get("folderPath", "")).replace("\\", "/") == path
    ]
    if len(matches) != 1 or not path.startswith("folders/") or not path.endswith(".yy"):
        raise ValidationError(f"Parent folder path '{parent_path}' must identify exactly one project folder")
    folder = matches[0]
    name = folder.get("name")
    if (
        not isinstance(name, str)
        or not name
        or folder.get("%Name", name) != name
        or folder.get("resourceType", "GMFolder") != "GMFolder"
    ):
        raise ValidationError(f"Malformed parent folder identity: {parent_path}")
    return {"name": name, "path": path}


# What other resources may ask of an asset without reading its whole file again.
_HEADER_KEYS = ("name", "%Name", "resourceType", "parentRoom", "parentObjectId")
_MAX_REMEMBERED_PROJECTS = 4


@dataclass
class _Findings:
    """What checking one asset found, and every outside fact those findings rest on."""

    facts: dict[tuple[Any, ...], Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _ResourceFile:
    """One resource file as it was read, kept between validations while the file is unchanged.

    The parsed document is held only for the validation that read it. What stays is its identity
    fields, the names other resources asked it for, and what checking it found.
    """

    __slots__ = ("path", "identity", "header", "embedded", "findings", "_data")

    def __init__(self, path: str, data: Any, identity: tuple[int, ...] | None = None):
        self.path, self.identity, self._data = path, identity, data
        self.header = {key: data[key] for key in _HEADER_KEYS if key in data} if isinstance(data, dict) else None
        self.embedded: dict[str, frozenset[str]] = {}
        self.findings: _Findings | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return (self.header or {}).get(key, default)

    def data(self) -> dict[str, Any]:
        data = self._data
        if data is None:
            data = self._data = load_json_loose(Path(self.path), for_writing=False)
        return data if isinstance(data, dict) else {}

    def release(self) -> None:
        self._data = None


_REMEMBERED: OrderedDict[str, dict[str, _ResourceFile]] = OrderedDict()
_REMEMBERED_LOCK = threading.Lock()


class _ProjectFiles:
    """The resource files of one project, each read again only after it changed."""

    def __init__(self, root: Path):
        self._key = os.fspath(root)
        with _REMEMBERED_LOCK:
            self._known = _REMEMBERED.get(self._key, {})
        self.current: dict[str, _ResourceFile] = {}

    def read(self, relative: str, path: str) -> _ResourceFile | None:
        """The file, or None when there is no regular file at ``path``."""
        identity = file_identity(path)
        if identity is None:
            return None
        found = self._known.get(relative)
        if found is None or found.identity != identity or found.path != path:
            data = load_json_loose(Path(path), for_writing=False)
            settled = identity == file_identity(path) and identity_is_settled(identity)
            found = _ResourceFile(path, data, identity if settled else None)
        self.current[relative] = found
        return found

    def remember(self, *, read_everything: bool) -> None:
        """Keep what was read for the next validation, without the parsed documents."""
        for resource in self.current.values():
            resource.release()
        files = self.current if read_everything else {**self._known, **self.current}
        with _REMEMBERED_LOCK:
            _REMEMBERED[self._key] = {
                relative: resource for relative, resource in files.items() if resource.identity is not None
            }
            _REMEMBERED.move_to_end(self._key)
            while len(_REMEMBERED) > _MAX_REMEMBERED_PROJECTS:
                _REMEMBERED.popitem(last=False)


class _ProjectGraph:
    """The project's registrations, and the checks each asset is put through.

    A check may look at the asset's own document and at ``fact``, and at nothing else: ``fact`` is
    how findings stay valid for an unchanged file only while everything around it is unchanged too.
    """

    def __init__(self, root: Path, project: dict[str, Any], result: ProjectValidationResult):
        self.root, self.project, self.result = root, project, result
        self._resolved_root = root.resolve()
        self._root_text = os.fspath(root)
        self._view = current_project_view(self._resolved_root)
        self.files = _ProjectFiles(root)
        self.assets: dict[str, _ResourceFile] = {}
        # Registered assets whose files have not been needed yet, with the name to read them by.
        self._unread: dict[str, str] = {}
        self.folders: dict[str, str] = {}
        self.groups: dict[str, tuple[str, str]] = {}
        self._safe: dict[str, Path | None] = {}
        self._facts: dict[tuple[Any, ...], Any] = {}
        self._findings: _Findings | None = None
        self._plain_directories: set[str] = set()
        # Files just listed without a link on the way, which need no look of their own.
        self.listed: frozenset[str] = frozenset()

    def is_file(self, value: str) -> bool:
        if value in self.listed:
            return True
        target = self.safe_path(value)
        return target is not None and target.is_file()

    def safe_path(self, value: Any) -> Path | None:
        """safe_project_path, resolved once per path for this validation run."""
        if not isinstance(value, str):
            return safe_project_path(self.root, value, resolved_root=self._resolved_root)
        if value in self.listed:
            return self.root / value
        if value not in self._safe:
            self._safe[value] = safe_project_path(
                self.root, value, resolved_root=self._resolved_root, plain_directories=self._plain_directories
            )
        return self._safe[value]

    def is_safe(self, value: Any) -> bool:
        """Whether a path in the project's data stays inside the project."""
        return (isinstance(value, str) and value in self.listed) or self.safe_path(value) is not None

    def names_in(self, directory: str) -> list[str]:
        """Names of what a project folder holds; an unreadable one raises OSError."""
        full = os.path.join(self._root_text, directory)
        view = self._view
        if view is not None and full in view.files and full not in view.links:
            return [path[len(full) + 1 :] for path in view.files[full]]
        return sorted(os.listdir(full))

    def fact(self, kind: str, *about: Any) -> Any:
        """One thing about the project outside the asset being checked, looked up once per validation."""
        query = (kind, *about)
        try:
            answer = self._facts[query]
        except KeyError:
            answer = self._facts[query] = getattr(self, f"_fact_{kind}")(*about)
        if self._findings is not None:
            self._findings.facts[query] = answer
        return answer

    def _fact_safe(self, path: str) -> bool:
        return self.is_safe(path)

    def _fact_file(self, path: str) -> bool:
        return self.is_file(path)

    def _fact_folder(self, path: str) -> str | None:
        return Path(self.result.yyp or "").stem if path == self.result.yyp else self.folders.get(path)

    def _fact_group(self, path: str) -> tuple[str, str] | None:
        return self.groups.get(path)

    def _fact_asset(self, path: str) -> tuple[Any, Any] | None:
        target = self.asset(path)
        return None if target is None else (target.get("name"), target.get("resourceType"))

    def _fact_room_ancestor(self, path: str) -> Any:
        room = self.asset(path)
        return None if room is None else room.get("parentRoom")

    def _fact_embedded(self, path: str, key: str) -> frozenset[str]:
        """Names embedded in a registered asset, read once per asset and key."""
        asset = self.asset(path)
        if asset is None:
            return frozenset()
        if key not in asset.embedded:
            asset.embedded[key] = frozenset(self.embedded_names(asset.data(), key))
        return asset.embedded[key]

    def _fact_gml_files(self, directory: str) -> tuple[str, ...]:
        """Names of the .gml files directly in a project folder."""
        try:
            return tuple(name for name in self.names_in(directory) if fnmatch.fnmatch(name, "*.gml"))
        except OSError:
            return ()

    def _fact_creation_code_files(self, directory: str) -> frozenset[str] | None:
        """Case-folded instance creation code files of a room folder; None when it cannot be listed."""
        room_dir = self.safe_path(directory)
        if room_dir is None or not room_dir.is_dir():
            return frozenset()
        try:
            names = {name.casefold() for name in self.names_in(directory)}
        except OSError:
            return None
        return frozenset(name for name in names if name.startswith("instancecreationcode_") and name.endswith(".gml"))

    def check_asset(self, path: str) -> None:
        """Report what is wrong with one registered asset, from memory when nothing it rests on changed."""
        asset = self.assets[path]
        findings = asset.findings
        if findings is None or not self._still_true(findings.facts):
            errors, warnings = self.result.errors, self.result.warnings
            self._findings = findings = _Findings()
            self.result.errors, self.result.warnings = findings.errors, findings.warnings
            try:
                self._check_document(asset.data(), path)
            finally:
                self._findings = None
                self.result.errors, self.result.warnings = errors, warnings
            asset.findings = findings
        self.result.errors += findings.errors
        self.result.warnings += findings.warnings

    def _still_true(self, facts: dict[tuple[Any, ...], Any]) -> bool:
        known = self._facts
        for query, answer in facts.items():
            if (known[query] if query in known else self.fact(*query)) != answer:
                return False
        return True

    def _check_document(self, asset: dict[str, Any], path: str) -> None:
        if not isinstance(asset.get("parent"), dict):
            self.error(path, "missing parent reference")
        self.walk(asset, path, path)
        self.containers(asset, path)
        self.embedded_identities(asset, path)
        self.file_references(asset, path)
        if asset.get("resourceType") == "GMObject":
            self.events(asset, path)
        if asset.get("resourceType") == "GMRoom":
            self.room(asset, path)
        if asset.get("resourceType") == "GMTimeline":
            self.timeline(asset, path)

    def error(self, location: str, message: str) -> None:
        self.result.errors.append(f"{location}: {message}")

    def array(self, value: Any, location: str) -> list[Any]:
        if not isinstance(value, list):
            self.error(location, "expected an array")
            return []
        return value

    def index(self, *, read_assets: bool = True) -> None:
        """Take in the project file; without ``read_assets``, an asset is read when something refers to it."""
        folded: set[str] = set()
        for folder in self.array(self.project.get("Folders", self.project.get("folders", [])), "Folders"):
            if not isinstance(folder, dict):
                self.error("Folders", "malformed folder entry")
                continue
            path, name = folder.get("folderPath"), folder.get("name")
            if (
                not isinstance(path, str)
                or not self.is_safe(path)
                or not path.replace("\\", "/").startswith("folders/")
                or not path.endswith(".yy")
                or not isinstance(name, str)
                or not name
            ):
                self.error("Folders", f"invalid folder identity {folder!r}")
                continue
            path = path.replace("\\", "/")
            if folder.get("resourceType", "GMFolder") != "GMFolder" or folder.get("%Name", name) != name:
                self.error(path, "mismatched folder identity or resourceType")
            if path.casefold() in folded:
                self.error(path, "duplicate folder path")
            folded.add(path.casefold())
            self.folders[path] = name
        for path in self.folders:
            parent = PurePosixPath(path).parent
            if parent.as_posix() != "folders" and parent.as_posix() + ".yy" not in self.folders:
                self.error(path, "missing enclosing folder")
        for field_name, prefix, resource_type in (
            ("TextureGroups", "texturegroups", "GMTextureGroup"),
            ("AudioGroups", "audiogroups", "GMAudioGroup"),
        ):
            for group in self.array(self.project.get(field_name, []), field_name):
                name = group.get("name") if isinstance(group, dict) else None
                if not isinstance(name, str) or not name:
                    self.error(field_name, "malformed group")
                    continue
                path = f"{prefix}/{name}"
                if (
                    not self.is_safe(path)
                    or group.get("resourceType", resource_type) != resource_type
                    or group.get("%Name", name) != name
                ):
                    self.error(field_name, "invalid group identity or resourceType")
                    continue
                if path in self.groups:
                    self.error(path, "duplicate group")
                self.groups[path] = (name, resource_type)
        # Default groups are built into GameMaker, including minimal exported projects.
        self.groups.setdefault("texturegroups/Default", ("Default", "GMTextureGroup"))
        self.groups.setdefault("audiogroups/audiogroup_default", ("audiogroup_default", "GMAudioGroup"))
        names: set[str] = set()
        folded.clear()
        for entry in self.array(self.project.get("resources", []), "resources"):
            ref = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(ref, dict):
                self.error("resources", "malformed resource entry")
                continue
            path, name = ref.get("path"), ref.get("name")
            if (
                not self.is_safe(path)
                or not isinstance(path, str)
                or not isinstance(name, str)
                or not name
                or not path.endswith(".yy")
            ):
                self.error("resources", f"unsafe or malformed resource {ref!r}")
                continue
            path = path.replace("\\", "/")
            folded_path, folded_name = path.casefold(), name.casefold()
            if folded_path in folded or folded_name in names:
                self.error(path, "duplicate resource name or path")
            folded.add(folded_path)
            names.add(folded_name)
            if read_assets:
                self.read_asset(path, name)
            else:
                self._unread[path] = name

    def read_asset(self, path: str, name: str) -> None:
        data = self.files.read(path, os.path.join(self._root_text, path))
        if data is None or data.header is None:
            self.error(path, _UNREADABLE_ASSET)
            return
        parts = path.split("/")
        expected = ASSET_RESOURCE_TYPES.get(parts[0])
        if expected is None or len(parts) != 3 or parts[-1] != f"{name}.yy":
            self.error(path, "unsupported resource location or filename")
        if expected is None or data.get("resourceType") != expected:
            self.error(path, f"expected resourceType {expected}")
        if data.get("name") != name or data.get("%Name", name) != name:
            self.error(path, "registered name does not match asset identity")
        self.assets[path] = data

    def asset(self, path: str) -> _ResourceFile | None:
        """The registered asset at ``path``, read now if it was not yet."""
        if path in self._unread:
            self.read_asset(path, self._unread.pop(path))
        return self.assets.get(path)

    def reference(self, value: Any, key: str, location: str, owner: str, expected: str | None = None) -> None:
        expected = expected or REFERENCE_TYPES.get(key)
        if value is None:
            return
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("name"), str)
            or not value.get("name")
            or not isinstance(value.get("path"), str)
            or not self.fact("safe", value["path"])
        ):
            self.error(location, "malformed or unsafe reference")
            return
        path, name = value["path"].replace("\\", "/"), value["name"]
        if key == "parent":
            wanted = self.fact("folder", path)
            if wanted is None or wanted != name:
                self.error(location, f"missing or mismatched parent folder '{path}'")
            return
        group = self.fact("group", path)
        if group is not None:
            target_name, target_type = group
        else:
            target = self.fact("asset", path)
            if target is None:
                self.error(location, f"missing registered target '{path}'")
                return
            target_name, target_type = target
            if expected and target_type != expected:
                self.error(location, f"wrong target type {target_type}; expected {expected}")
                return
            # Embedded references name an item inside the resource identified by path.
            if key in {"frameId", "inheritedItemId", "propertyId", "instanceId"}:
                if name in self.fact("embedded", path, key):
                    if key == "inheritedItemId" and path not in self.room_ancestors(owner):
                        self.error(location, "inherited item does not belong to an ancestor room")
                    if key == "frameId" and path != owner:
                        self.error(location, "sprite frame does not belong to its owning sprite")
                    return
                self.error(location, f"missing embedded identity '{name}' in '{path}'")
                return
        if target_name != name:
            self.error(location, f"reference name '{name}' does not match target '{target_name}'")
        if expected and target_type != expected:
            self.error(location, f"wrong target type {target_type}; expected {expected}")

    @staticmethod
    def embedded_names(data: dict[str, Any], key: str) -> set[str]:
        wanted = (
            {"GMSpriteFrame"}
            if key == "frameId"
            else {"GMRInstance"}
            if key == "instanceId"
            else {"GMRInstance", "GMRSpriteGraphic", "GMRSequence", "GMRParticleSystem"}
        )
        if key == "propertyId":
            wanted = {"GMObjectProperty"}
        if key == "inheritedItemId":
            wanted.update(ROOM_LAYER_TYPES)
        names: set[str] = set()

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("resourceType") in wanted and isinstance(value.get("name"), str):
                    names.add(value["name"])
                children = value.values()
            elif isinstance(value, list):
                children = value
            else:
                return
            for child in children:
                if isinstance(child, (dict, list)):
                    walk(child)

        if key == "frameId":
            walk(data.get("frames", []))
        elif key == "propertyId":
            walk(data.get("properties", []))
        else:
            walk(data.get("layers", []))
        return names

    def room_ancestors(self, owner: str) -> set[str]:
        paths: set[str] = set()
        current = owner
        while True:
            ref = self.fact("room_ancestor", current)
            target = ref.get("path") if isinstance(ref, dict) else None
            if not isinstance(target, str):
                break
            target = target.replace("\\", "/")
            if target in paths:
                break
            paths.add(target)
            current = target
        return paths

    def walk(self, value: Any, location: str, owner: str, key: str = "", track_type: str = "") -> None:
        if key == "groupParent" and isinstance(value, str):
            # ConfigValues store every override as a string; the IDE writes a
            # cleared parent as the literal text "null".
            if not value or value == "null":
                return
            value = {"name": value, "path": f"texturegroups/{value}"}
        if isinstance(value, str) and key in REFERENCE_TYPES:
            try:
                value = json.loads(strip_trailing_commas(value))
            except (ValueError, TypeError):
                self.error(location, "invalid serialized configuration reference")
                return
        if key == "Id":
            # Id in asset channels is a reference; lowercase keyframe id and other
            # primitive embedded identifiers are not project registrations.
            if track_type in TRACK_REFERENCE_TYPES or isinstance(value, dict):
                self.reference(
                    value,
                    "frameId" if track_type == "GMSpriteFramesTrack" else key,
                    location,
                    owner,
                    TRACK_REFERENCE_TYPES.get(track_type),
                )
            return
        if key in REFERENCE_TYPES or key in {"parent", "inheritedItemId", "propertyId", "instanceId"}:
            self.reference(value, key, location, owner)
            return
        if isinstance(value, dict):
            if isinstance(value.get("propertyId"), dict) and isinstance(value.get("objectId"), dict):
                if value["propertyId"].get("path") != value["objectId"].get("path"):
                    self.error(location, "property reference and declaring object disagree")
            if "path" in value and "name" in value and not "resourceType" in value:
                self.reference(value, key, location, owner, TRACK_REFERENCE_TYPES.get(track_type))
                return
            track_type = (
                value.get("resourceType", track_type)
                if str(value.get("resourceType", "")).endswith("Track")
                else track_type
            )
            for child_key, child in value.items():
                if child_key == "instanceCreationOrder":
                    continue  # Room-local references are checked with inheritance below.
                # A plain value under any other key has nothing to check, and most values are that.
                if not isinstance(child, (dict, list)) and child_key not in _CHECKED_VALUE_KEYS:
                    continue
                self.walk(child, f"{location}.{child_key}", owner, child_key, track_type)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if isinstance(child, (dict, list)) or key in _CHECKED_VALUE_KEYS:
                    self.walk(child, f"{location}[{index}]", owner, key, track_type)
        elif isinstance(value, str) and key in REFERENCE_TYPES:
            self.error(location, "reference must be an object")

    def events(self, data: dict[str, Any], path: str, *, check_files: bool = True) -> None:
        from .event_model import event_filename_from_entry, parse_event_filename

        directory = path.rpartition("/")[0]
        expected: set[str] = set()
        for event in self.array(data.get("eventList", []), f"{path}.eventList"):
            if not isinstance(event, dict):
                self.error(path, "malformed event")
                continue
            try:
                if event.get("resourceType", "GMEvent") != "GMEvent":
                    raise ValidationError("invalid event resourceType")
                if type(event.get("eventType")) is not int or type(event.get("eventNum")) is not int:
                    raise ValidationError("eventType and eventNum must be integers")
                filename = event_filename_from_entry(event)
                if event["eventNum"] < 0 or (event["eventType"] in {-1, 0, 1, 4, 12} and event["eventNum"] != 0):
                    raise ValidationError("invalid event subtype")
                if event["eventType"] != 4 and event.get("collisionObjectId") is not None:
                    raise ValidationError("non-collision event has a collision target")
            except (ValueError, TypeError, ValidationError) as exc:
                self.error(path, f"invalid event: {exc}")
                continue
            if filename in expected:
                self.error(path, f"duplicate event identity '{filename}'")
            expected.add(filename)
            identity = filename.removesuffix(".gml")
            # IDE versions also serialize unnamed events. Do not rewrite/reject those.
            if any(event.get(k) not in (None, "", identity) for k in ("name", "%Name")):
                self.error(path, f"event identity does not match '{filename}'")
            if not check_files:
                continue
            if not self.fact("file", f"{directory}/{filename}" if directory else filename):
                if event.get("name") or event.get("%Name") or event.get("eventType") == 4:
                    self.error(path, f"event file is missing: {filename}")
                else:
                    self.result.warnings.append(f"{path}: metadata-only empty event: {filename}")
        for name in self.fact("gml_files", directory) if check_files else ():
            if name in expected:
                continue
            try:
                parse_event_filename(name)
            except ValidationError:
                continue
            self.error(path, f"orphaned event file: {name}")

    def room_order(self) -> None:
        seen: set[str] = set()
        for index, node in enumerate(self.array(self.project.get("RoomOrderNodes", []), "RoomOrderNodes")):
            location = f"RoomOrderNodes[{index}]"
            if not isinstance(node, dict) or not isinstance(node.get("roomId"), dict):
                self.error(location, "expected a room-reference node")
                continue
            reference = node["roomId"]
            self.walk(node, location, self.result.yyp or "")
            path = reference.get("path")
            if isinstance(path, str):
                normalized = path.replace("\\", "/").casefold()
                if normalized in seen:
                    self.error(location, "duplicate room-order entry")
                seen.add(normalized)

    def file_reference(
        self,
        value: Any,
        location: str,
        owner: str,
        *,
        extensions: frozenset[str] | None = None,
        project_relative: bool = False,
        check_files: bool = True,
        optional: bool = True,
    ) -> str | None:
        if optional and value in (None, ""):
            return None
        if not isinstance(value, str) or not value:
            self.error(location, "expected a file-reference string")
            return None
        normalized = value.replace("\\", "/")
        if project_relative:
            if normalized.startswith("${project_dir}/"):
                normalized = normalized.removeprefix("${project_dir}/")
            elif "/" not in normalized:
                normalized = str(PurePosixPath(owner).parent / normalized)
        else:
            if "/" in normalized:
                self.error(location, "expected an asset-relative file basename")
                return None
            normalized = str(PurePosixPath(owner).parent / normalized)
        if not self.fact("safe", normalized) or "${" in normalized:
            self.error(location, "unsafe file reference")
            return None
        if extensions is not None and PurePosixPath(normalized).suffix.lower() not in extensions:
            self.error(location, "wrong referenced file type")
        if check_files and not self.fact("file", normalized):
            self.error(location, "referenced file is missing or not a regular file")
        return normalized

    def file_references(self, data: dict[str, Any], path: str, *, check_files: bool = True) -> None:
        resource_type = str(data.get("resourceType"))
        fields = ASSET_FILE_FIELDS.get(resource_type, {})

        def fields_in(value: dict[str, Any], location: str) -> None:
            for key, extensions in fields.items():
                if key in value:
                    self.file_reference(
                        value[key], f"{location}.{key}", path, extensions=extensions, check_files=check_files
                    )
            if resource_type == "GMExtension" and "optionsFile" in value:
                self.file_reference(
                    value["optionsFile"],
                    f"{location}.optionsFile",
                    path,
                    extensions=frozenset({".json"}),
                    check_files=False,
                )
            if resource_type == "GMRoom" and "creationCodeFile" in value:
                parent = value.get("parentRoom", data.get("parentRoom"))
                parent_path = parent.get("path") if isinstance(parent, dict) else None
                parent_asset = (
                    self.fact("asset", parent_path.replace("\\", "/")) if isinstance(parent_path, str) else None
                )
                inherited = (
                    value.get("inheritCode", data.get("inheritCode")) is True
                    and parent_asset is not None
                    and parent_asset[1] == "GMRoom"
                )
                self.file_reference(
                    value["creationCodeFile"],
                    f"{location}.creationCodeFile",
                    path,
                    extensions=frozenset({".gml"}),
                    project_relative=True,
                    check_files=check_files and not inherited,
                )

        fields_in(data, path)
        configs = data.get("ConfigValues", {})
        if isinstance(configs, dict):
            for name, config in configs.items():
                if isinstance(config, dict):
                    fields_in(config, f"{path}.ConfigValues.{name}")
        if resource_type == "GMRoom":

            def instances(value: Any, location: str) -> None:
                if isinstance(value, dict):
                    if value.get("resourceType") == "GMRInstance":
                        fields_in({"inheritCode": False, **value}, location)
                        configs = value.get("ConfigValues", {})
                        if isinstance(configs, dict):
                            for name, config in configs.items():
                                if isinstance(config, dict):
                                    fields_in(
                                        {"inheritCode": value.get("inheritCode", False), **config},
                                        f"{location}.ConfigValues.{name}",
                                    )
                    for key, child in value.items():
                        if isinstance(child, (dict, list)):
                            instances(child, f"{location}.{key}")
                elif isinstance(value, list):
                    for index, child in enumerate(value):
                        if isinstance(child, (dict, list)):
                            instances(child, f"{location}[{index}]")

            instances(data.get("layers", []), f"{path}.layers")
        if resource_type == "GMExtension":
            for index, item in enumerate(self.array(data.get("files", []), f"{path}.files")):
                location = f"{path}.files[{index}]"
                if not isinstance(item, dict) or item.get("resourceType", "GMExtensionFile") != "GMExtensionFile":
                    self.error(location, "malformed extension file entry")
                    continue
                filename = item.get("filename")
                virtual = isinstance(filename, str) and filename.lower().endswith(".ext") and item.get("kind") == 4
                self.file_reference(
                    filename, location + ".filename", path, check_files=check_files and not virtual, optional=False
                )
                configs = item.get("ConfigValues", {})
                if isinstance(configs, dict):
                    for name, config in configs.items():
                        if isinstance(config, dict) and "filename" in config:
                            configured_filename = config["filename"]
                            configured_virtual = (
                                isinstance(configured_filename, str)
                                and configured_filename.lower().endswith(".ext")
                                and config.get("kind", item.get("kind")) == 4
                            )
                            self.file_reference(
                                configured_filename,
                                f"{location}.ConfigValues.{name}.filename",
                                path,
                                check_files=check_files and not configured_virtual,
                                optional=False,
                            )
                # GameMaker itself writes extension files with an empty identity.
                if any(item.get(k, filename) not in ("", filename) for k in ("name", "%Name")):
                    self.error(location, "mismatched extension file identity")
                for proxy_index, proxy in enumerate(self.array(item.get("ProxyFiles", []), location + ".ProxyFiles")):
                    proxy_location = f"{location}.ProxyFiles[{proxy_index}]"
                    if not isinstance(proxy, dict) or proxy.get("resourceType", "GMProxyFile") != "GMProxyFile":
                        self.error(proxy_location, "malformed extension proxy file")
                        continue
                    self.file_reference(
                        proxy.get("name"), proxy_location + ".name", path, check_files=check_files, optional=False
                    )
                    configs = proxy.get("ConfigValues", {})
                    if isinstance(configs, dict):
                        for name, config in configs.items():
                            if isinstance(config, dict) and "name" in config:
                                self.file_reference(
                                    config["name"],
                                    f"{proxy_location}.ConfigValues.{name}.name",
                                    path,
                                    check_files=check_files,
                                    optional=False,
                                )
                    if proxy.get("%Name", proxy.get("name")) != proxy.get("name"):
                        self.error(proxy_location, "mismatched extension proxy identity")

    def included_files(self) -> None:
        seen: set[str] = set()
        for index, item in enumerate(self.array(self.project.get("IncludedFiles", []), "IncludedFiles")):
            location = f"IncludedFiles[{index}]"
            if not isinstance(item, dict) or item.get("resourceType", "GMIncludedFile") != "GMIncludedFile":
                self.error(location, "malformed included-file entry")
                continue
            name, directory = item.get("name"), item.get("filePath")
            if (
                not isinstance(name, str)
                or not name
                or "/" in name
                or "\\" in name
                or not isinstance(directory, str)
                or not directory.replace("\\", "/").startswith("datafiles")
                or item.get("%Name", name) != name
            ):
                self.error(location, "invalid included-file identity or directory")
                continue
            relative = directory.replace("\\", "/") + "/" + name
            target = self.safe_path(relative)
            if target is None or relative.split("/")[0] != "datafiles":
                self.error(location, "unsafe included-file path")
                continue
            if relative.casefold() in seen:
                self.error(location, "duplicate included-file path")
            seen.add(relative.casefold())
            if not self.is_file(relative):
                self.error(location, "included file is missing or not a regular file")

    def room(self, data: dict[str, Any], path: str, *, check_files: bool = True) -> None:
        layers_seen: set[str] = set()
        instances: set[str] = set()
        items_seen: set[str] = set()
        room_parent = str(PurePosixPath(path).parent)
        creation_code_files = self.fact("creation_code_files", room_parent) if check_files else None

        def layers(value: Any, location: str) -> None:
            for layer in self.array(value, location):
                if not isinstance(layer, dict) or not isinstance(layer.get("name"), str) or not layer["name"]:
                    self.error(location, "malformed layer")
                    continue
                name = layer["name"]
                if name in layers_seen:
                    self.error(location, f"duplicate layer identity '{name}'")
                layers_seen.add(name)
                if layer.get("%Name", name) != name:
                    self.error(location, "mismatched layer identity")
                if layer.get("resourceType") not in ROOM_LAYER_TYPES:
                    self.error(location, "invalid layer resourceType")
                for item in self.array(layer.get("instances", []), location + ".instances"):
                    if (
                        not isinstance(item, dict)
                        or not isinstance(item.get("name"), str)
                        or not item["name"]
                        or item.get("resourceType") != "GMRInstance"
                    ):
                        self.error(location, "malformed instance")
                        continue
                    if layer.get("resourceType") != "GMRInstanceLayer":
                        self.error(location, "instance stored on a non-instance layer")
                    name = item["name"]
                    if name in items_seen or item.get("%Name", name) != name:
                        self.error(location, f"duplicate or mismatched instance identity '{name}'")
                    instances.add(name)
                    items_seen.add(name)
                    if item.get("objectId") is None and item.get("inheritedItemId") is None:
                        self.error(location, f"instance '{name}' has no object reference")
                    if check_files:
                        self.instance_creation_code(
                            item,
                            location,
                            path,
                            room_parent=room_parent,
                            creation_code_files=creation_code_files,
                        )
                for collection, item_type, reference_key in (
                    ("sprites", "GMRSpriteGraphic", "spriteId"),
                    ("sequences", "GMRSequence", "sequenceId"),
                    ("particleSystems", "GMRParticleSystem", "particleSystemId"),
                ):
                    for item in self.array(layer.get(collection, []), location + "." + collection):
                        if (
                            not isinstance(item, dict)
                            or not isinstance(item.get("name"), str)
                            or not item["name"]
                            or item.get("resourceType") != item_type
                        ):
                            self.error(location, f"malformed {collection} item")
                            continue
                        if layer.get("resourceType") != "GMRAssetLayer":
                            self.error(location, f"{collection} item stored on a non-asset layer")
                        if item.get(reference_key) is None and item.get("inheritedItemId") is None:
                            self.error(location, f"{collection} item has no resource reference")
                        if item["name"] in items_seen or item.get("%Name", item["name"]) != item["name"]:
                            self.error(location, f"duplicate or mismatched {collection} identity")
                        items_seen.add(item["name"])
                layers(layer.get("layers", []), location + ".layers")

        layers(data.get("layers", []), path + ".layers")
        inherited: set[str] = set()
        ancestor = data.get("parentRoom")
        visited = {path}
        while isinstance(ancestor, dict) and isinstance(ancestor.get("path"), str):
            ancestor_path = ancestor["path"]
            if self.fact("asset", ancestor_path) is None:
                break
            if ancestor_path in visited:
                break  # Graph-cycle diagnostic is emitted separately.
            visited.add(ancestor_path)
            inherited.update(self.fact("embedded", ancestor_path, "instanceId"))
            ancestor = self.fact("room_ancestor", ancestor_path)
        valid_instances = instances | inherited
        ordered: set[str] = set()
        for entry in self.array(data.get("instanceCreationOrder", []), path + ".instanceCreationOrder"):
            name = entry if isinstance(entry, str) else entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or name not in valid_instances:
                self.error(path, f"creation order references missing instance '{name}'")
                continue
            if name in ordered:
                self.error(path, f"duplicate creation-order instance '{name}'")
            ordered.add(name)
            if isinstance(entry, dict):
                ref_path = entry.get("path")
                if (
                    not isinstance(ref_path, str)
                    or not self.fact("safe", ref_path)
                    or ref_path.replace("\\", "/") not in visited
                    or name not in self.fact("embedded", ref_path.replace("\\", "/"), "instanceId")
                ):
                    self.error(path, f"creation-order instance '{name}' has wrong room path")
        if instances - ordered:
            self.error(path, f"instances missing from creation order: {sorted(instances - ordered)}")

    def instance_creation_code(
        self,
        item: dict[str, Any],
        location: str,
        path: str,
        *,
        room_parent: str | None = None,
        creation_code_files: frozenset[str] | None = None,
    ) -> None:
        """``hasCreationCode`` must match GameMaker's InstanceCreationCode_<instance>.gml file."""
        name = item["name"]
        if item.get("inheritCode") is True and isinstance(item.get("inheritedItemId"), dict):
            return  # The code lives with the ancestor room's instance.
        filename = f"InstanceCreationCode_{name}.gml"
        if creation_code_files is not None and "/" not in name and "\\" not in name:
            if filename.casefold() not in creation_code_files:
                has_file = False
            else:
                parent = room_parent if room_parent is not None else str(PurePosixPath(path).parent)
                has_file = self.fact("file", f"{parent}/{filename}")
        else:
            parent = room_parent if room_parent is not None else str(PurePosixPath(path).parent)
            has_file = self.fact("file", f"{parent}/{filename}")
        has_code = item.get("hasCreationCode") is True
        if has_code and not has_file:
            self.error(location, f"instance '{name}' has creation code but InstanceCreationCode_{name}.gml is missing")
        elif has_file and not has_code:
            # GameMaker ignores the file, so the code silently never runs.
            self.result.warnings.append(
                f"{location}: InstanceCreationCode_{name}.gml exists but instance '{name}' does not set hasCreationCode"
            )

    def timeline(self, data: dict[str, Any], path: str, *, check_files: bool = True) -> None:
        from .event_model import event_filename_from_entry

        seen: set[int] = set()
        for item in self.array(data.get("momentList", []), f"{path}.momentList"):
            if not isinstance(item, dict) or type(item.get("moment")) is not int or item["moment"] < 0:
                self.error(path, "malformed timeline moment")
                continue
            moment = item["moment"]
            if moment in seen or item.get("resourceType", "GMMoment") != "GMMoment":
                self.error(path, "duplicate moment or invalid timeline moment type")
            seen.add(moment)
            event = item.get("evnt")
            try:
                if (
                    not isinstance(event, dict)
                    or event.get("resourceType", "GMEvent") != "GMEvent"
                    or type(event.get("eventType")) is not int
                    or type(event.get("eventNum")) is not int
                ):
                    raise ValidationError("malformed timeline event")
                event_filename_from_entry(event)
            except (TypeError, ValueError, ValidationError) as exc:
                self.error(path, f"invalid timeline event: {exc}")
            if check_files and not self.fact("file", str(PurePosixPath(path).parent / f"moment_{moment}.gml")):
                self.error(path, f"timeline code is missing: moment_{moment}.gml")

    def embedded_identities(self, data: dict[str, Any], path: str) -> None:
        """Validate local identities without mistaking them for YYP registrations."""
        collections = {
            "GMSprite": (("frames", "GMSpriteFrame"), ("layers", "GMImageLayer")),
            "GMObject": (("properties", "GMObjectProperty"),),
        }
        for key, resource_type in collections.get(str(data.get("resourceType")), ()):
            seen: set[str] = set()
            for item in self.array(data.get(key, []), f"{path}.{key}"):
                if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
                    self.error(path, f"malformed embedded {key} identity")
                    continue
                name = item["name"]
                if name in seen or item.get("%Name", name) != name or item.get("resourceType") != resource_type:
                    self.error(path, f"duplicate or mismatched embedded {key} identity/type '{name}'")
                seen.add(name)

    def cycles(self, key: str) -> None:
        completed: set[str] = set()
        for start in self.assets:
            current = start
            seen: set[str] = set()
            while current in self.assets and current not in completed:
                if current in seen:
                    self.error(start, f"cyclic {key} inheritance")
                    break
                seen.add(current)
                ref = self.assets[current].get(key)
                target = ref.get("path") if isinstance(ref, dict) else None
                current = target.replace("\\", "/") if isinstance(target, str) else ""
            completed.update(seen)

    def containers(self, value: Any, location: str) -> None:
        """Check collection shape without prescribing every version-specific field."""
        array_keys = {
            "frames",
            "layers",
            "tracks",
            "Keyframes",
            "eventList",
            "momentList",
            "properties",
            "overriddenProperties",
            "views",
            "channels",
            "points",
            "assets",
            "paths",
            "sprites",
            "sequences",
            "particleSystems",
        }
        if isinstance(value, dict):
            for key, child in value.items():
                # Keyframe Channels is a keyed dictionary, animcurve channels an array.
                if key in array_keys and not isinstance(child, list):
                    self.error(f"{location}.{key}", "expected an array")
                if key == "Channels" and not isinstance(child, dict):
                    self.error(f"{location}.{key}", "expected keyed channels object")
                if key == "Keyframes" and isinstance(child, list):
                    ids: set[str] = set()
                    for item in child:
                        identity = item.get("id") if isinstance(item, dict) else None
                        if not isinstance(identity, str) or not identity or identity in ids:
                            self.error(f"{location}.{key}", "missing or duplicate keyframe identity")
                        else:
                            ids.add(identity)
                self.containers(child, f"{location}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                self.containers(child, f"{location}[{index}]")


def _ignored(name: str, _at_root: bool) -> bool:
    return name in _IGNORED


def validate_project_after_mutation(project_root: str | Path) -> ProjectValidationResult:
    """Validate all registered assets and embedded references without changing files."""
    root = Path(project_root).resolve()
    result = ProjectValidationResult(True)
    try:
        yyp_path = find_yyp(root)
    except (GMSError, ValueError) as exc:
        return ProjectValidationResult(False, [str(exc)])
    result.yyp = yyp_path.name
    if safe_project_path(root, result.yyp) is None:
        return ProjectValidationResult(False, ["Unsafe project file path"])
    project = read_project_data(yyp_path)
    if not isinstance(project, dict):
        return ProjectValidationResult(False, [f"Invalid project JSON: {result.yyp}"], yyp=result.yyp)
    graph = _ProjectGraph(root, project, result)
    plain_files, has_links = listed_plain_files(root, _ignored) or (frozenset(), True)
    graph.listed = plain_files
    graph.index()
    for path in graph.assets:
        graph.check_asset(path)
    graph.room_order()
    graph.included_files()
    graph.walk(project.get("TextureGroups", []), "TextureGroups", result.yyp)
    graph.cycles("parentObjectId")
    graph.cycles("parentRoom")
    yy_files = project_files(root, (".yy",), skip=_ignored)
    for relative in yy_files:
        name = relative.rsplit("/", 1)[-1]
        if relative in graph.assets or name in _IGNORED or name.endswith(".inherited.yy"):
            continue  # A registered asset has already been read as JSON above.
        if relative.startswith("options/") and name.endswith((".desktop.yy", ".android.yy")):
            continue
        if not graph.is_safe(relative):
            graph.error(relative, "unsafe JSON path")
        else:
            document = graph.files.read(relative, os.path.join(root, relative))
            if document is None or document.header is None:
                graph.error(relative, "Invalid JSON")
    graph.files.remember(read_everything=True)
    result.success = not result.errors
    return result


def validate_asset_metadata_references(project_root: str | Path, relative_path: str, data: dict[str, Any]) -> None:
    """Preflight generated metadata, including self-owned frames, without writes."""
    root = Path(project_root).resolve()
    yyp = find_yyp(root)
    if safe_project_path(root, yyp.name) is None:
        raise ValidationError("Unsafe project file path")
    project = read_project_data(yyp)
    if not isinstance(project, dict):
        raise ValidationError("Malformed project")
    result = ProjectValidationResult(True, yyp=yyp.name)
    graph = _ProjectGraph(root, project, result)
    # Only what the new asset refers to has to be sound. Problems elsewhere in the project are not
    # this asset's: post-mutation validation compares them with the project before the change.
    graph.listed = (listed_plain_files(root, _ignored) or (frozenset(), True))[0]
    graph.index(read_assets=False)
    preexisting = len(result.errors)
    graph._unread.pop(relative_path, None)
    graph.assets[relative_path] = _ResourceFile(os.path.join(root, relative_path), data)
    # An omitted logical parent is assigned after metadata preflight. All other
    # references, including self-owned sprite frames, must already be valid.
    graph.walk({key: value for key, value in data.items() if key != "parent"}, relative_path, relative_path)
    graph.containers(data, relative_path)
    graph.embedded_identities(data, relative_path)
    graph.file_references(data, relative_path, check_files=False)
    if data.get("resourceType") == "GMRoom":
        graph.room(data, relative_path, check_files=False)
    if data.get("resourceType") == "GMObject":
        graph.events(data, relative_path, check_files=False)
    if data.get("resourceType") == "GMTimeline":
        graph.timeline(data, relative_path, check_files=False)
    graph.files.remember(read_everything=False)
    if result.errors[preexisting:]:
        raise ValidationError("Invalid asset metadata: " + "; ".join(result.errors[preexisting:]))
