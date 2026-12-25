"""
Shared utilities for GameMaker asset management
"""

import json
import re
import sys
import uuid
import struct
import zlib
import secrets
from pathlib import Path
from typing import Dict, Iterable, Any, List
import os
import stat

from .exceptions import AmbiguousProjectError, GMSError, ProjectNotFoundError, ValidationError
from .path_safety import FileMemory
from gms_mcp.project_detection import resolve_project_directory as resolve_gm_project_directory

# ---- make console prints Unicode-safe on Windows -----------------
import sys, os

# Skip reconfiguration if running in test suite or if PYTHONIOENCODING is already set
# (indicates the parent process has already configured encoding)
if os.name == "nt" and not os.environ.get("GMS_TEST_SUITE") and not os.environ.get("PYTHONIOENCODING"):
    try:  # Python 3.7+
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        # Older Pythons - fall back to write-through helper
        import io

        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)
# ------------------------------------------------------------------


# ------------------------------------------------------------------
# JSON Utilities
# ------------------------------------------------------------------
def _iter_json_structural_characters(raw_text: str):
    """Yield non-string JSON punctuation without parsing the document."""
    in_string = False
    escaped = False
    for index, character in enumerate(raw_text):
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        else:
            yield index, character


# A whole string literal (consumed so that nothing inside it is inspected), or a comma outside
# any string that is followed only by whitespace before a closing bracket. An unterminated
# string runs to the end of the text, as does a lone trailing backslash inside one.
_STRING_OR_TRAILING_COMMA = re.compile(r""""(?:[^"\\]|\\(?:.|\Z))*(?:"|\Z)|,(?=\s*[}\]])""", re.DOTALL)


def _trailing_comma_positions(raw_text: str):
    for match in _STRING_OR_TRAILING_COMMA.finditer(raw_text):
        if raw_text[match.start()] == ",":
            yield match.start()


_TRAILING_COMMA = re.compile(r",(?=\s*[}\]])")
# The whole text, provided no string literal in it holds something that looks like a trailing comma.
_NO_COMMA_LOOKALIKE = re.compile(r'(?:[^"]++|"(?:[^"\\,]++|\\[^,]|,(?!\s*[}\]]))*+")*+')


def strip_trailing_commas(raw_text: str) -> str:
    """Remove JSON-breaking trailing commas without changing string contents."""
    # GameMaker ends every member with a comma, so this runs on almost every file read. Telling
    # strings from structure match by match costs several times more than parsing the result.
    if _NO_COMMA_LOOKALIKE.fullmatch(raw_text):
        return _TRAILING_COMMA.sub("", raw_text)
    pieces = []
    position = 0
    for index in _trailing_comma_positions(raw_text):
        pieces.append(raw_text[position:index])
        position = index + 1
    pieces.append(raw_text[position:])
    return "".join(pieces)


def _has_trailing_commas(raw_text: str) -> bool:
    return next(_trailing_comma_positions(raw_text), None) is not None


MAX_JSON_BYTES = 64 * 1024 * 1024


def _read_text_preserving_newlines(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"JSON input must be a regular file: {path}")
        if info.st_size > MAX_JSON_BYTES:
            raise ValueError(f"JSON input exceeds the {MAX_JSON_BYTES}-byte size limit: {path}")
        with os.fdopen(descriptor, "rb", closefd=False) as file_handle:
            content = file_handle.read(MAX_JSON_BYTES + 1)
        if len(content) > MAX_JSON_BYTES:
            raise ValueError(f"JSON input exceeds the {MAX_JSON_BYTES}-byte size limit: {path}")
        return content.decode("utf-8")
    finally:
        os.close(descriptor)


def load_json_loose(path: Path, *, for_writing: bool = True) -> Dict[str, Any] | None:
    """Load a (possibly trailing-comma) JSON file.

    ``for_writing=False`` is for data that is only looked at: numbers do not carry the spelling
    a writer has to give back to GameMaker.
    """
    try:
        raw = _read_text_preserving_newlines(path)
    except FileNotFoundError:
        return None
    return parse_json_loose(raw, for_writing=for_writing)


def parse_json_loose(raw: str, *, for_writing: bool = True) -> Dict[str, Any] | None:
    """Parse (possibly trailing-comma) JSON text, or return None when it is not JSON."""
    from .gm_json import GMFloat

    # Text that is already strict JSON comes through the stripping unchanged.
    if _TRAILING_COMMA.search(raw):
        raw = strip_trailing_commas(raw)
    try:
        return json.loads(raw, parse_float=GMFloat if for_writing else None)
    except json.JSONDecodeError:
        return None


def save_pretty_json(path: Path, data: Dict[str, Any]):
    """Pretty-print JSON (no trailing commas) - for compatibility."""
    atomic_write_text(path, _render_json_for_existing_path(path, data, default_trailing_commas=False))


def save_pretty_json_gm(path: Path, data: Dict[str, Any]):
    """Pretty-print JSON with GameMaker-style trailing commas."""
    atomic_write_text(path, _render_json_for_existing_path(path, data, default_trailing_commas=True))


def save_json_loose(path: Path | str, data: Dict[str, Any]):
    """Save data as JSON with GameMaker-style trailing commas."""
    if isinstance(path, str):
        path = Path(path)
    atomic_write_text(path, _render_json_for_existing_path(path, data, default_trailing_commas=True))


def save_json(data, file_path):
    """Save data as JSON to a file with GameMaker-style trailing commas."""
    dir_path = os.path.dirname(file_path)
    if dir_path:  # Only create directory if there is one
        os.makedirs(dir_path, exist_ok=True)
    path = Path(file_path)
    atomic_write_text(path, _render_json_for_existing_path(path, data, default_trailing_commas=True))


def _render_json_for_existing_path(
    path: Path,
    data: Dict[str, Any],
    *,
    default_trailing_commas: bool,
) -> str:
    """Render JSON without expanding an existing compact GameMaker file."""
    original = ""
    try:
        original = _read_text_preserving_newlines(path)
    except FileNotFoundError:
        pass

    # GameMaker's own layout is kept byte-for-byte: only the lines whose data changed
    # differ afterwards. A hand-formatted file keeps the formatting it already had.
    # The proof is on the bytes, so the .resource_order sidecar is covered as well.
    from . import gm_json

    try:
        if original:
            # A file with no trailing commas at all ("{}", strict JSON) proves nothing.
            layout = gm_json.detect_layout(original) if _has_trailing_commas(original) else None
            if layout is not None:
                rendered = gm_json.dumps(data, layout)
                gm_json.remember_layout(rendered, layout)
                return rendered
        elif os.path.splitext(str(path))[1].lower() in {".yy", ".yyp"} and gm_json.looks_like_modern_resource(data):
            return gm_json.dumps(data)
    except (TypeError, ValueError):
        pass  # Not representable natively; fall through to the generic renderer.

    indent: int | str = 2
    trailing_commas = default_trailing_commas
    final_newline = False
    line_ending = "\n"
    if original:
        for line in original.splitlines():
            indentation = line[: len(line) - len(line.lstrip(" \t"))]
            if indentation and line[len(indentation) :].strip():
                indent = indentation
                break
        trailing_commas = _has_trailing_commas(original)
        line_ending = "\r\n" if "\r\n" in original else "\n"
        final_newline = original.endswith(("\r\n", "\n"))

        compact_body = original[: -len(line_ending)] if final_newline else original
        if "\r" not in compact_body and "\n" not in compact_body:
            rendered = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if trailing_commas:
                rendered = add_trailing_commas(rendered)
            return rendered + (line_ending if final_newline else "")

    rendered = json.dumps(data, indent=indent, ensure_ascii=False)
    if line_ending != "\n":
        rendered = rendered.replace("\n", line_ending)
    if trailing_commas:
        rendered = add_trailing_commas(rendered)
    if final_newline:
        rendered += line_ending
    return rendered


def _create_sibling_temporary(target: Path) -> Path:
    """Create an empty, uniquely named temporary next to ``target``.

    ``tempfile.mkstemp`` always creates mode 0600, so a file replaced through it silently loses
    group/other read access. This temporary is created with 0666 and the kernel applies the
    umask, exactly as for any newly created file.
    """
    while True:
        candidate = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
        try:
            os.close(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
            return candidate
        except FileExistsError:
            continue


def _adopt_existing_mode(temporary: Path, target: Path) -> None:
    """Give a written temporary the permission bits of the file it is about to replace."""
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        return
    os.chmod(temporary, mode)


def atomic_write_text(path: Path | str, content: str, encoding: str = "utf-8") -> None:
    """Atomically replace a text file after writing content to a temp file in the same directory.

    The replaced file keeps its permission bits; a new file gets the usual umask-derived mode.
    """
    target = path if isinstance(path, Path) else Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _create_sibling_temporary(target)
    try:
        with tmp_path.open("w", encoding=encoding, newline="") as file_handle:
            file_handle.write(content)
            file_handle.flush()
            os.fsync(file_handle.fileno())
        _adopt_existing_mode(tmp_path, target)
        from .transactions import _path_fingerprint, mark_transaction_path_owned

        expected = _path_fingerprint(tmp_path)
        tmp_path.replace(target)
        mark_transaction_path_owned(target, expected_fingerprint=expected)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_bytes(path: Path | str, content: bytes) -> None:
    """Publish generated bytes with ownership proof captured before replacement.

    Like ``atomic_write_text``, a replaced file keeps its permission bits.
    """
    from .transactions import _path_fingerprint, transactional_replace, transactional_unlink

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = _create_sibling_temporary(target)
    try:
        with temporary.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _adopt_existing_mode(temporary, target)
        expected = _path_fingerprint(temporary)
        transactional_replace(temporary, target, expected_fingerprint=expected)
    finally:
        if temporary.exists() or temporary.is_symlink():
            transactional_unlink(temporary)


# ------------------------------------------------------------------
# Project Management
# ------------------------------------------------------------------
def find_yyp(project_root: str | Path) -> Path:
    """Return the project's single .yyp file.

    A GameMaker project folder holds exactly one project file. A second one (a stray copy, a
    rename leftover) makes "the project" ambiguous, so every resolver refuses instead of
    guessing which one the IDE, Igor and other agents will use.
    """
    root = Path(project_root)
    yyp_files = sorted(
        (path for path in root.glob("*.yyp") if path.is_file()), key=lambda path: (path.name.casefold(), path.name)
    )
    if not yyp_files:
        raise ProjectNotFoundError(f"No .yyp file found in project root: {root}")
    if len(yyp_files) > 1:
        names = ", ".join(path.name for path in yyp_files)
        raise AmbiguousProjectError(
            f"Multiple .yyp files found in {root}: {names}. A GameMaker project folder must contain exactly "
            "one .yyp; move or delete the extra project files, then retry.",
            details={"project_root": str(root), "yyp_files": [path.name for path in yyp_files]},
        )
    return yyp_files[0]


def ensure_directory(path: Path):
    """Create directory if it doesn't exist."""
    path.mkdir(parents=True, exist_ok=True)


def verify_parent_path_exists(yyp_data: Dict[str, Any], parent_path: str) -> bool:
    """Check if the parent folder path exists in the project's folder structure."""
    # Empty parent path is considered valid (root level)
    if not parent_path:
        return True

    # Check both "Folders" and "folders" keys for compatibility
    folders = yyp_data.get("Folders", []) or yyp_data.get("folders", [])
    for folder in folders:
        if folder.get("folderPath") == parent_path:
            return True
    return False


_DEFAULT_ASSET_FOLDER_NAMES = {
    "animcurve": "Animation Curves",
    "font": "Fonts",
    "note": "Notes",
    "object": "Objects",
    "path": "Paths",
    "room": "Rooms",
    "script": "Scripts",
    "sequence": "Sequences",
    "shader": "Shaders",
    "sound": "Sounds",
    "sprite": "Sprites",
    "tileset": "Tile Sets",
    "timeline": "Timelines",
}


@FileMemory
def _logical_parent_path(asset_file: str) -> str | None:
    data = load_json_loose(Path(asset_file), for_writing=False)
    parent = data.get("parent") if isinstance(data, dict) else None
    path = parent.get("path") if isinstance(parent, dict) else None
    return path if isinstance(path, str) else None


def ensure_default_asset_parent(project_root: Path, asset_kind: str, folder_prefix: str) -> str:
    """Resolve or create a deterministic logical folder for an unparented asset."""
    root = Path(project_root).resolve()
    yyp_path = find_yyp(root)
    from .project_validation import safe_project_path

    if safe_project_path(root, yyp_path.name) is None:
        raise ValidationError("Unsafe project file path")
    project_data = read_project_data(yyp_path)
    if not isinstance(project_data, dict):
        raise ValidationError(f"Could not load GameMaker project: {yyp_path}")

    folders = project_data.get("Folders")
    if folders is None:
        folders = project_data.get("folders", [])
    if not isinstance(folders, list):
        raise ValidationError(f"GameMaker project has an invalid Folders list: {yyp_path}")

    defined_paths: Dict[str, Dict[str, Any]] = {}
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        folder_path = folder.get("folderPath")
        if isinstance(folder_path, str):
            defined_paths[folder_path] = folder
    canonical_name = _DEFAULT_ASSET_FOLDER_NAMES.get(asset_kind, folder_prefix.replace("_", " ").title())
    canonical_path = f"folders/{canonical_name}.yy"

    for defined_path in sorted(defined_paths, key=str.casefold):
        if defined_path.casefold() == canonical_path.casefold():
            return defined_path

    comparable_parents: Dict[str, int] = {}
    plain_directories: set[str] = set()
    resource_prefix = f"{folder_prefix}/"
    for resource in project_data.get("resources", []) or []:
        resource_id = resource.get("id") if isinstance(resource, dict) else None
        resource_path = resource_id.get("path") if isinstance(resource_id, dict) else None
        if not isinstance(resource_path, str) or not resource_path.replace("\\", "/").startswith(resource_prefix):
            continue
        asset_path = safe_project_path(root, resource_path, resolved_root=root, plain_directories=plain_directories)
        parent_path = _logical_parent_path(asset_path) if asset_path is not None else None
        if parent_path in defined_paths:
            comparable_parents[parent_path] = comparable_parents.get(parent_path, 0) + 1

    if comparable_parents:
        return sorted(comparable_parents, key=lambda path: (-comparable_parents[path], path.casefold()))[0]

    project_data = load_json_loose(yyp_path)  # To change; what was looked at above is shared.
    if not isinstance(project_data, dict):
        raise ValidationError(f"Could not load GameMaker project: {yyp_path}")
    folders = project_data.get("Folders")
    if folders is None:
        folders = project_data.pop("folders", [])
    if not insert_into_folders(folders, canonical_name, canonical_path):
        raise ValidationError(f"Could not create default GameMaker folder: {canonical_path}")
    project_data["Folders"] = folders
    save_pretty_json_gm(yyp_path, project_data)
    print(f"[OK] Added default {asset_kind} folder '{canonical_path}' to {yyp_path.name}")
    return canonical_path


# ------------------------------------------------------------------
# YYP Management
# ------------------------------------------------------------------
def insert_into_resources(resources: List[Dict], asset_name: str, asset_path: str):
    """Insert a new resource where the project's own ordering puts it.

    Existing entries are never reordered: the .yyp is shared with the IDE and with
    other tools that edit it line by line.
    """
    # Check for duplicates (safely handle malformed entries)
    for r in resources:
        existing_name = r.get("id", {}).get("name") if isinstance(r.get("id"), dict) else None
        if existing_name == asset_name:
            print(f"'{asset_name}' already present in .yyp - skipping insertion")
            return False

    from .gm_order import RESOURCE_ORDERINGS, insert_ordered

    insert_ordered(resources, {"id": {"name": asset_name, "path": asset_path}}, RESOURCE_ORDERINGS)
    return True


def insert_into_folders(folders: List[Dict], folder_name: str, folder_path: str):
    """Insert a new folder into the Folders array in alphabetical order."""
    # Check for duplicates
    if any(f["folderPath"] == folder_path for f in folders):
        print(f"Folder '{folder_path}' already exists - skipping insertion")
        return False

    from .gm_order import FOLDER_ORDERINGS, insert_ordered

    # Existing entries keep their positions; see insert_into_resources.
    insert_ordered(
        folders,
        {
            "$GMFolder": "",
            "%Name": folder_name,
            "folderPath": folder_path,
            "name": folder_name,
            "resourceType": "GMFolder",
            "resourceVersion": "2.0",
        },
        FOLDER_ORDERINGS,
    )

    return True


# ------------------------------------------------------------------
# UUID Generation
# ------------------------------------------------------------------
def generate_uuid() -> str:
    """Generate a UUID in the format GameMaker expects (32 hex characters, no dashes)."""
    return str(uuid.uuid4()).replace("-", "")


# ------------------------------------------------------------------
# File Templates
# ------------------------------------------------------------------
def create_dummy_png(file_path, width=64, height=64):
    """Create a dummy PNG file for sprites using basic binary data."""
    path = Path(file_path)
    if path.parent:
        os.makedirs(path.parent, exist_ok=True)

    try:
        width_value = int(width)
        height_value = int(height)
    except (TypeError, ValueError):
        width_value = 1
        height_value = 1
    if width_value <= 0:
        width_value = 1
    if height_value <= 0:
        height_value = 1

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        length = struct.pack(">I", len(data))
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return length + chunk_type + data + struct.pack(">I", crc)

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width_value, height_value, 8, 6, 0, 0, 0)
    row = b"\x00" + (b"\x00" * (width_value * 4))
    raw = row * height_value
    compressed = zlib.compress(raw)
    png_data = signature + _chunk(b"IHDR", ihdr_data) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")

    atomic_write_bytes(path, png_data)


def load_json(file_path):
    """Load and parse a JSON file, handling GameMaker's trailing commas."""
    try:
        content = _read_text_preserving_newlines(Path(file_path))

        from .gm_json import GMFloat

        # GameMaker ends members with a comma, which Python's json module refuses.
        if _TRAILING_COMMA.search(content):
            content = strip_trailing_commas(content)
        return json.loads(content, parse_float=GMFloat)

    except FileNotFoundError:
        raise FileNotFoundError(f"File not found: {file_path}")
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in {file_path}: {e}")


@FileMemory
def _is_json(path: str) -> bool:
    try:
        content = _read_text_preserving_newlines(Path(path))
        json.loads(strip_trailing_commas(content) if _TRAILING_COMMA.search(content) else content)
    except Exception:
        return False
    return True


def json_problems(project_root: str | Path, relative_paths: Iterable[str]) -> Dict[str, str]:
    """The project files that ``load_json`` refuses, each with the reason."""
    prefix = os.path.join(os.path.abspath(project_root), "")
    refused = [relative for relative in relative_paths if not _is_json(prefix + relative)]
    found = {relative: json_problem(os.fspath(Path(project_root) / relative)) for relative in refused}
    return {relative: problem for relative, problem in found.items() if problem is not None}


def json_problem(file_path) -> str | None:
    """Why ``load_json`` refuses a file, or None when it reads it."""
    if _is_json(os.path.abspath(file_path)):
        return None
    try:
        load_json(file_path)
    except Exception as exc:
        return str(exc)
    return None


def _load_json_for_reading(path: str) -> Dict[str, Any] | None:
    return load_json_loose(Path(path))


# A .yyp takes longer to parse than the rest of a small read, and one tool call can ask for it
# several times. Callers only look at what they are given.
read_project_data = FileMemory(_load_json_for_reading, max_files=2)


def read_json_shared(file_path) -> Dict[str, Any]:
    """What ``load_json`` returns for a project file, shared with other callers: it must not be changed."""
    data = read_project_data(os.path.abspath(file_path))
    return load_json(file_path) if data is None else data


def detect_asset_format_version(project_root: Path, asset_type: str) -> str | None:
    """
    Detect the version string used for top-level $GM* tags for a given asset type folder.

    Example: objects/<name>/<name>.yy commonly contains {"$GMObject": "v1", ...}
    This function returns the value ("v1", "", etc.) found in the first asset file scanned.

    Returns None if no existing assets are found (caller should keep defaults).
    """
    try:
        asset_dir = (Path(project_root) / asset_type).resolve()
        if not asset_dir.exists() or not asset_dir.is_dir():
            return None

        for subdir in asset_dir.iterdir():
            if not subdir.is_dir():
                continue
            yy_files = list(subdir.glob("*.yy"))
            if not yy_files:
                continue
            try:
                data = load_json(yy_files[0])
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            for key in data.keys():
                if isinstance(key, str) and key.startswith("$GM"):
                    return str(data.get(key, ""))
    except Exception:
        return None
    return None


def add_trailing_commas(json_str: str) -> str:
    """Add GameMaker-style trailing commas without changing string contents."""
    insert_positions = set()
    for index, character in _iter_json_structural_characters(json_str):
        if character not in "}]":
            continue
        previous_index = index - 1
        while previous_index >= 0 and json_str[previous_index].isspace():
            previous_index -= 1
        if previous_index >= 0 and json_str[previous_index] not in "[{,":
            insert_positions.add(previous_index + 1)

    return "".join(("," if index in insert_positions else "") + character for index, character in enumerate(json_str))


def validate_name(name, asset_type, allow_constructor=False, config=None):
    """Validate asset name follows configurable naming conventions.

    Args:
        name: The asset name to validate
        asset_type: The type of asset (e.g., 'object', 'sprite', 'script')
        allow_constructor: If True, allow PascalCase for constructor scripts
        config: Optional NamingConfig instance. If None, uses cached config.

    Raises:
        ValueError: If the name doesn't match the configured pattern
    """
    # Handle None input
    if name is None:
        raise ValueError("Asset name cannot be None")

    # Get config (uses caching)
    if config is None:
        from .naming_config import get_config

        config = get_config()

    # Check if naming validation is enabled
    if not config.naming_enabled:
        return  # Skip all validation

    # Get the rule for this asset type
    rule = config.get_rule(asset_type)
    if not rule:
        return  # No rule defined for this type, skip validation

    # Handle constructor scripts specially
    if asset_type == "script" and allow_constructor:
        if config.allows_pascal_constructors("script"):
            if re.match(r"^[A-Z][a-zA-Z0-9]*$", name):
                return  # Valid PascalCase constructor name

    # Get the pattern for validation
    pattern = rule.get("pattern")
    if not pattern:
        return  # No pattern defined, skip validation

    # Validate against the pattern
    try:
        matched = re.match(pattern, name)
    except (re.error, TypeError) as exc:
        raise ValueError(
            f"The naming pattern for {asset_type} assets ({pattern!r}) is not a valid regular expression: {exc}. "
            "Fix naming.rules in .gms-mcp.json (or ~/.gms-mcp/config.json)."
        ) from exc
    if not matched:
        # Build a helpful error message
        prefix = rule.get("prefix", "")
        description = rule.get("description", "")

        if isinstance(prefix, list):
            prefix_str = " or ".join(f"'{p}'" for p in prefix)
        elif prefix:
            prefix_str = f"'{prefix}'"
        else:
            prefix_str = ""

        # The convention is the project's choice, so say where to change it.
        how_to_change = (
            f" A project with another convention sets naming.rules.{asset_type} (or naming.enabled: false) "
            "in .gms-mcp.json next to the .yyp."
        )
        # Use description if available, otherwise build message from prefix
        if description:
            raise ValueError(
                f"{asset_type.capitalize()} name '{name}' invalid: {description.rstrip('.')}.{how_to_change}"
            )
        elif prefix_str:
            raise ValueError(
                f"{asset_type.capitalize()} name '{name}' must start with {prefix_str} prefix.{how_to_change}"
            )
        else:
            raise ValueError(
                f"{asset_type.capitalize()} name '{name}' does not match expected naming pattern.{how_to_change}"
            )


def validate_working_directory():
    """
    Validate that we're in a GameMaker project directory with helpful error messages.
    Returns the .yyp filename if valid; raises when there is no project file or more than one.
    """
    try:
        yyp_file = find_yyp(Path.cwd())
    except ProjectNotFoundError:
        message = (
            "ERROR: No .yyp file found in current directory\n"
            f"Current directory: {os.getcwd()}\n\n"
            "SOLUTION:\n"
            "   - cd into the directory that contains your .yyp file, OR\n"
            "   - run with: gms --project-root <path-to-gamemaker-project>, OR\n"
            "   - set env var: GM_PROJECT_ROOT or PROJECT_ROOT=<absolute path to gamemaker project>\n\n"
            "EXPLANATION: CLI tools require direct access to the GameMaker project file (.yyp)."
        )
        raise ProjectNotFoundError(message) from None

    print(f"[OK] Found GameMaker project: {yyp_file.name}")
    return yyp_file.name


def _list_yyp_files(directory: Path) -> List[Path]:
    """Return sorted .yyp files in a directory."""
    try:
        return sorted(directory.glob("*.yyp"))
    except Exception:
        return []


def resolve_project_directory(project_root_arg: str | Path | None = None) -> Path:
    return resolve_gm_project_directory(project_root_arg)


def find_yyp_file():
    """Return the name of the single .yyp file in the current directory (see ``find_yyp``)."""
    return find_yyp(Path.cwd()).name


def check_resource_conflicts(yyp_data, resource_name, resource_path):
    """
    Check for resource conflicts before creation.
    Returns (can_create, conflict_type, message)
    """
    resources = yyp_data.get("resources", [])

    for resource in resources:
        existing_name = resource.get("id", {}).get("name")
        existing_path = resource.get("id", {}).get("path")

        if existing_name == resource_name:
            if existing_path == resource_path:
                return (
                    False,
                    "exact_duplicate",
                    f"Resource '{resource_name}' already registered with path '{resource_path}'",
                )
            else:
                return (
                    False,
                    "name_conflict",
                    f"Resource name '{resource_name}' already exists but points to '{existing_path}' instead of '{resource_path}'. Clean up the duplicate first.",
                )
        elif existing_path == resource_path:
            return False, "path_conflict", f"Path '{resource_path}' already used by resource '{existing_name}'"

    return True, None, None


def find_duplicate_resources(yyp_data):
    """
    Find all resources whose names collide in the project.

    GameMaker resource names are case-insensitive (``o_Player`` and ``o_player`` are the same
    asset to the compiler and on case-insensitive file systems), so names are grouped by their
    case-folded form, the same way project validation compares them.
    Returns dict of {resource_name (as first registered): [list of conflicting entries]}
    """
    resources = yyp_data.get("resources", [])
    groups: Dict[str, List[Dict[str, Any]]] = {}

    for i, resource in enumerate(resources):
        name = resource.get("id", {}).get("name")
        if name:
            groups.setdefault(str(name).casefold(), []).append(
                {"index": i, "name": name, "path": resource.get("id", {}).get("path"), "entry": resource}
            )

    # Return only duplicates
    return {entries[0]["name"]: entries for entries in groups.values() if len(entries) > 1}


def dedupe_resources(yyp_data, interactive=True):
    """
    Remove duplicate resource entries from the project.

    Interactive mode keeps the entry the user picks for each name; non-interactive mode keeps
    the first registration. Every other entry of that name is removed.
    Returns (modified_data, removed_count, report)
    """
    duplicates = find_duplicate_resources(yyp_data)
    removed_count = 0
    report = []

    if not duplicates:
        return yyp_data, 0, ["No duplicate resources found."]

    resources = yyp_data.get("resources", [])
    removed_indexes: set[int] = set()

    for resource_name, entries in duplicates.items():
        report.append(f"\n[SCAN] Found {len(entries)} entries for '{resource_name}':")

        for entry in entries:
            report.append(f"  - Index {entry['index']}: {entry['path']}")

        keep_index = 0
        if interactive:
            print(f"\nFound {len(entries)} entries for '{resource_name}':")
            for i, entry in enumerate(entries):
                print(f"  {i}: {entry['path']}")

            while True:
                try:
                    choice = input(f"Keep which entry? (0-{len(entries) - 1}, or 'a' to keep first): ").strip().lower()
                    if choice == "a":
                        keep_index = 0
                        break
                    keep_index = int(choice)
                    if 0 <= keep_index < len(entries):
                        break
                    print(f"Please enter a number between 0 and {len(entries) - 1}")
                except ValueError:
                    print("Please enter a valid number or 'a'")

            report.append(f"  [OK] Keeping: {entries[keep_index]['path']}")
        else:
            report.append(f"  [OK] Keeping first: {entries[0]['path']}")

        for i, entry in enumerate(entries):
            if i != keep_index:
                report.append(f"  [ERROR] Removing: {entry['path']}")
                removed_indexes.add(entry["index"])
                removed_count += 1

    yyp_data["resources"] = [resource for i, resource in enumerate(resources) if i not in removed_indexes]
    return yyp_data, removed_count, report


def update_yyp_file(resource_entry, project_root: str | Path | None = None):
    """Add a resource entry to the main .yyp file with duplicate checking."""
    yyp_file = find_yyp(Path(project_root).resolve()) if project_root is not None else find_yyp_file()

    try:
        project_data = load_json(yyp_file)
    except Exception as e:
        print(f"Error loading project file: {e}")
        return False

    # Check for conflicts before creating
    resource_name = resource_entry["id"]["name"]
    resource_path = resource_entry["id"]["path"]

    can_create, conflict_type, message = check_resource_conflicts(project_data, resource_name, resource_path)

    if not can_create:
        print(f"[ERROR] Resource creation failed: {message}")
        if conflict_type == "name_conflict":
            print("[INFO] Suggestion: Use 'gms maintenance dedupe-resources' to clean up duplicates")
        return False

    # Add the resource where the project's own ordering puts it.
    from .gm_order import RESOURCE_ORDERINGS, insert_ordered

    resources = project_data.get("resources", [])
    insert_ordered(resources, resource_entry, RESOURCE_ORDERINGS)
    project_data["resources"] = resources

    try:
        save_json(project_data, yyp_file)
        print(f"[OK] Added '{resource_name}' to {yyp_file}")
        return True
    except Exception as e:
        print(f"Error saving project file: {e}")
        return False


def validate_parent_path(parent_path):
    """Validate that a parent folder path exists in the project's .yyp Folders list.

    If the folder is missing the process now aborts instead of only emitting
    a warning - this prevents dangling assets from being created.
    """
    return validate_parent_path_for_project(Path.cwd(), parent_path)


def validate_parent_path_for_project(project_root: str | Path, parent_path: str) -> bool:
    """Validate a logical parent path against a specific GameMaker project."""
    if not parent_path:
        return True

    try:
        yyp_file = find_yyp(Path(project_root).resolve())
        project_data = load_json_loose(yyp_file)
        if not isinstance(project_data, dict):
            raise ValidationError(f"Could not load GameMaker project: {yyp_file}")
        from .project_validation import safe_project_path

        if safe_project_path(Path(project_root).resolve(), parent_path) is None:
            raise ValidationError(f"Unsafe parent folder path: {parent_path}")
        if parent_path == yyp_file.name:
            return True  # Explicit, intentional root placement.
        folders = project_data.get("Folders", project_data.get("folders", []))
        if not isinstance(folders, list):
            raise ValidationError("Project Folders must be an array")
        folder_paths = {folder.get("folderPath", "") for folder in folders if isinstance(folder, dict)}

        if parent_path in folder_paths:
            return True

        available = sorted(path for path in folder_paths if path)
        choices = "".join(f"\n  - {path}" for path in available) if available else " (the project has no folders yet)"
        raise ValidationError(
            f"Parent folder path '{parent_path}' not found in the project. "
            f"Leave the parent path out to use the default folder, or use an existing folder:{choices}"
        )
    except GMSError:
        raise
    except Exception as exc:
        raise ValidationError(f"Error validating parent path '{parent_path}': {exc}") from exc


def remove_folder_from_yyp(folder_path, force=False, dry_run=False):
    """
    Remove a folder from the .yyp file.

    Args:
        folder_path: The folder path to remove (e.g., "folders/Cursor Test.yy")
        force: If True, skip safety checks for assets in the folder
        dry_run: If True, don't actually save changes, just report what would happen

    Returns:
        (success: bool, message: str, assets_in_folder: list)
    """
    yyp_file = find_yyp_file()

    try:
        project_data = load_json(yyp_file)
    except Exception as e:
        return False, f"Error loading project file: {e}", []

    # Check if folder exists
    folders = project_data.get("Folders", [])
    folder_to_remove = None

    for folder in folders:
        if folder.get("folderPath") == folder_path:
            folder_to_remove = folder
            break

    if not folder_to_remove:
        return False, f"Folder '{folder_path}' not found in project", []

    # The folder's subtree: "folders/A.yy" owns "folders/A/B.yy", "folders/A/B/C.yy", ...
    subtree_prefix = folder_path[: -len(".yy")] + "/" if folder_path.endswith(".yy") else folder_path + "/"
    subfolders = [
        str(folder.get("folderPath", ""))
        for folder in folders
        if isinstance(folder, dict) and str(folder.get("folderPath", "")).startswith(subtree_prefix)
    ]
    removed_paths = {folder_path, *subfolders}

    # Check for assets that live anywhere in the subtree (unless force is True)
    assets_in_folder = []
    if not force:
        from .path_safety import project_file_path

        project_root = Path(yyp_file).resolve().parent
        unreadable = []
        for resource in project_data.get("resources", []):
            resource_path = resource.get("id", {}).get("path", "")
            if not resource_path:
                continue
            try:
                resource_file_path = project_file_path(resource_path, project_root=project_root)
                if not os.path.exists(resource_file_path):
                    continue
                resource_data = load_json(resource_file_path)
                parent_path = resource_data.get("parent", {}).get("path", "")
            except Exception as exc:
                # An asset we cannot read might live in this folder; never guess that it does not.
                unreadable.append(f"  - {resource_path}: {exc}")
                continue
            if parent_path in removed_paths:
                assets_in_folder.append(
                    {
                        "name": resource.get("id", {}).get("name", ""),
                        "path": resource_path,
                        "type": resource_data.get("resourceType", "Unknown"),
                        "folder": parent_path,
                    }
                )

        problems = []
        if subfolders:
            problems.append(
                f"it contains {len(subfolders)} subfolders:\n" + "\n".join(f"  - {path}" for path in subfolders)
            )
        if assets_in_folder:
            problems.append(
                f"it contains {len(assets_in_folder)} assets:\n"
                + "\n".join(f"  - {asset['name']} ({asset['type']})" for asset in assets_in_folder)
            )
        if unreadable:
            problems.append(
                f"{len(unreadable)} assets could not be read, so their folder is unknown:\n" + "\n".join(unreadable)
            )
        if problems:
            return (
                False,
                f"Cannot remove folder '{folder_path}' - "
                + "\n".join(problems)
                + "\n\nMove or remove these first, or use --force to remove the folder and its subfolders anyway.",
                assets_in_folder,
            )

    # Remove the folder and its subfolders from the Folders list (force never leaves orphaned children).
    project_data["Folders"] = [f for f in folders if not (isinstance(f, dict) and f.get("folderPath") in removed_paths)]
    folder_name = folder_to_remove.get("name", folder_path)
    nested = f" and {len(subfolders)} subfolders" if subfolders else ""

    if dry_run:
        return True, f"Would remove folder '{folder_name}'{nested} from project", assets_in_folder
    try:
        save_json(project_data, yyp_file)
        return True, f"Successfully removed folder '{folder_name}'{nested} from project", assets_in_folder
    except Exception as e:
        return False, f"Error saving project file: {e}", assets_in_folder


def list_folders_in_yyp():
    """
    List all folders in the .yyp file.

    Returns:
        (success: bool, folders: list, message: str)
    """
    yyp_file = find_yyp_file()

    try:
        project_data = load_json(yyp_file)
        folders = project_data.get("Folders", [])

        folder_list = []
        for folder in folders:
            folder_list.append(
                {"name": folder.get("name", ""), "path": folder.get("folderPath", ""), "full_entry": folder}
            )

        # Sort by name for consistent output
        folder_list.sort(key=lambda f: f["name"].lower())

        return True, folder_list, f"Found {len(folder_list)} folders in project"

    except Exception as e:
        return False, [], f"Error loading project file: {e}"
