"""Filesystem path safety helpers for project-local asset tools."""

import contextlib
import contextvars
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterator

from .exceptions import ValidationError


def validate_resource_name(name: Any, kind: str) -> str:
    """Reject resource names that can be interpreted as filesystem paths."""
    if name is None:
        raise ValidationError(f"Invalid {kind} name: cannot be empty")

    candidate = str(name)
    if not candidate.strip():
        raise ValidationError(f"Invalid {kind} name: cannot be empty")
    if candidate != candidate.strip():
        # A stripped copy would be checked while the caller writes the original ("My Note "),
        # so the name is refused instead of silently normalised.
        raise ValidationError(f"Invalid {kind} name: {name!r} has leading or trailing whitespace")

    windows_path = PureWindowsPath(candidate)
    if (
        Path(candidate).is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or "/" in candidate
        or "\\" in candidate
        or any(character in candidate for character in '\x00<>:"|?*')
        or any(ord(character) < 32 for character in candidate)
        or candidate.endswith(".")
        or candidate.split(".", 1)[0].casefold()
        in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
        or candidate in {".", ".."}
    ):
        raise ValidationError(f"Invalid {kind} name: {name}")

    return candidate


# Version-control metadata at the project root. Git's local clones hard-link the source
# repository's object files into it, so its link counts say nothing about the project. No tool
# path may reach into it (project_child_path refuses), so a link there cannot carry a tool's write.
_VCS_METADATA_DIRECTORIES = frozenset({".git", ".hg", ".svn"})


def _is_vcs_metadata_name(name: str) -> bool:
    return name.casefold() in _VCS_METADATA_DIRECTORIES


def _is_in_vcs_metadata(root_text: str, directory: str) -> bool:
    """Whether ``directory``, at or below the project root, is the root's version-control metadata."""
    return _is_vcs_metadata_name(directory[len(root_text) :].lstrip(os.sep).split(os.sep, 1)[0])


def _plain_descendant(root: str, relative: str, plain_directories: set[str] | None = None) -> str | None:
    """``relative`` under the resolved ``root`` when no component is a link, else None.

    Without a link in it, a path below a resolved root is its own resolved form, which one lstat
    per component below the root proves; ``Path.resolve`` looks up every component from the
    filesystem root. None means only that the caller has to resolve the path in full.
    ``plain_directories`` remembers proven directories for the length of one operation.
    """
    if os.name == "nt" or not relative or relative.startswith("/") or "\x00" in relative:
        return None
    parts = [part for part in relative.split("/") if part not in ("", ".")]
    if ".." in parts or (parts and _is_vcs_metadata_name(parts[0])):
        return None
    current = root.rstrip("/")
    last = len(parts) - 1
    for index, part in enumerate(parts):
        current = f"{current}/{part}"
        if plain_directories is not None and current in plain_directories:
            continue
        try:
            mode = os.lstat(current).st_mode
        except (FileNotFoundError, NotADirectoryError):
            # Nothing below a missing entry exists either, so no link can be there.
            return "/".join([current, *parts[index + 1 :]])
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return None
        if plain_directories is not None and index < last and stat.S_ISDIR(mode):
            plain_directories.add(current)
    return current or None


# A relative path that means the same on every system: no drive, backslash, or empty, "." or ".." part.
_PLAIN_RELATIVE_PATH = re.compile(r"(?:(?!\.\.?/)[^/\\:\x00]+/)*(?!\.\.?\Z)[^/\\:\x00]+")


class PlainPaths:
    """Recognises, for many paths of one operation, those that need no resolving.

    ``holds(relative)`` is True for a path spelt plainly whose every folder and last part is known to be
    no link: joined to the resolved root, it is its own resolved form. False only means that the caller
    has to look closer.
    """

    def __init__(self, resolved_root: Path):
        self._root_text = os.fspath(resolved_root).rstrip("/")
        self._directories: set[str] = set()
        self._view = current_project_view(resolved_root)

    def holds(self, relative: str) -> bool:
        if _PLAIN_RELATIVE_PATH.fullmatch(relative) is None or relative != relative.strip():
            return False
        view = self._view
        if view is not None and not view.links and not view.unlisted and relative[0] != ".":
            # Without any link in the project, and with all of it listed, nothing in it leads elsewhere.
            return True
        return _plain_descendant(self._root_text, relative, self._directories) is not None


def project_child_path(*parts: Any, project_root: Path | None = None, kind: str = "path") -> Path:
    """Resolve a child path and ensure it remains inside the project root, outside its VCS metadata."""
    root = Path(project_root).resolve() if project_root is not None else Path.cwd().resolve()
    plain = _plain_descendant(os.fspath(root), str(parts[0])) if len(parts) == 1 else None
    if plain is not None:
        return Path(plain)
    target = root.joinpath(*(str(part) for part in parts)).resolve()

    try:
        relative = target.relative_to(root)
    except ValueError:
        raise ValidationError(f"Invalid {kind}: resolved path escapes the project root")
    if relative.parts and _is_vcs_metadata_name(relative.parts[0]):
        raise ValidationError(f"Invalid {kind}: version-control metadata is off limits")

    return target


def project_relative_path(path: Any, *, project_root: Path, kind: str = "path") -> Path:
    """Validate an untrusted project-relative path on POSIX and Windows."""
    candidate = str(path)
    windows = PureWindowsPath(candidate)
    if (
        not candidate
        or Path(candidate).is_absolute()
        or windows.drive
        or windows.root
        or "\\" in candidate
        or ".." in Path(candidate).parts
        or "\x00" in candidate
        or ":" in candidate
    ):
        forward = candidate.replace("\\", "/")
        if forward != candidate and not (windows.root or ".." in windows.parts or ":" in forward or "\x00" in forward):
            # Only the separators are wrong: say so rather than calling a plain relative path traversal.
            raise ValidationError(f"Invalid {kind}: use forward slashes, as in {forward}")
        raise ValidationError(f"Invalid {kind}: expected a project-relative path without traversal")
    return project_child_path(candidate, project_root=project_root, kind=kind)


_ESCAPING_LINK_MESSAGE = "Project contains a filesystem link that escapes the approved project root"
_MULTIPLY_LINKED_MESSAGE = "Project contains a multiply-linked file; external write confinement cannot be proven"


@dataclass(frozen=True)
class ProjectTreeViolation:
    """The first entry that stops a project tree from being provably contained."""

    kind: str
    relative_path: str
    message: str


def _resolves_inside(path: str, root: Path) -> bool:
    try:
        Path(path).resolve(strict=False).relative_to(root)
    except (OSError, ValueError):
        return False
    return True


_REDIRECTING_REPARSE_TAGS = frozenset(
    {getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C), getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)}
)


def is_link_or_junction(info: os.stat_result) -> bool:
    """True for a symlink or a Windows junction, from an ``lstat`` result.

    Other Windows reparse points (OneDrive and other cloud placeholders, deduplicated
    files) store data in place and do not redirect, so they are not links.
    """
    if stat.S_ISLNK(info.st_mode):
        return True
    if not getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    return getattr(info, "st_reparse_tag", 0) in _REDIRECTING_REPARSE_TAGS


def _tree_violation(root_text: str, kind: str, path: str) -> ProjectTreeViolation:
    relative = Path(os.path.relpath(path, root_text)).as_posix()
    message = _ESCAPING_LINK_MESSAGE if kind == "escaping_link" else _MULTIPLY_LINKED_MESSAGE
    return ProjectTreeViolation(kind=kind, relative_path=relative, message=message)


# How old a directory's last change must be before its identity can stand for its contents. A
# second change within one timestamp step of a coarse filesystem clock leaves the same identity.
_SETTLED_NS = 3_000_000_000
_DirectoryIdentity = tuple[int, int, int, int]


def file_identity(path: str | Path) -> tuple[int, ...] | None:
    """What changes whenever the file's content does, or None when there is no regular file."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def identity_is_settled(identity: tuple[int, ...]) -> bool:
    """Whether a later change to the file is certain to give it another identity.

    Two changes within one step of the filesystem's clock leave the same timestamps. A clock that
    shows fractions of a millisecond steps at least every few milliseconds; others by up to 2 s.
    """
    changed = max(identity[3:])
    step = 100_000_000 if identity[3] % 1_000_000 and identity[4] % 1_000_000 else _SETTLED_NS
    return time.time_ns() - changed > step


class FileMemory:
    """What ``compute(path)`` said about each file, asked again only once that file has changed.

    ``compute`` may depend on nothing but the path and the file's content. A value is handed to
    every caller, so none of them may change it.
    """

    def __init__(self, compute: Callable[[str], Any], *, max_files: int = 50_000):
        self._compute = compute
        self._max_files = max_files
        self._values: dict[str, tuple[tuple[int, ...], Any]] = {}

    def __call__(self, path: str | Path) -> Any:
        text = os.fspath(path)
        # Taken before the file is read: a change made in between shows as another identity later.
        identity = file_identity(text)
        known = self._values.get(text)
        if known is not None and known[0] == identity:
            return known[1]
        value = self._compute(text)
        if identity is not None and os.path.isabs(text) and identity_is_settled(identity):
            if len(self._values) >= self._max_files and text not in self._values:
                self._values.clear()
            self._values[text] = (identity, value)
        return value


@dataclass(eq=False)
class ProjectView:
    """A project's directories in walking order, and what each holds, as one pass over them found it."""

    directories: list[tuple[str, os.stat_result]]
    subdirectories: dict[str, list[str]]
    files: dict[str, list[str]]
    links: dict[str, list[str]]
    # Whether some directory could not be listed, so that a link may be there unseen.
    unlisted: bool = False
    # Answers worked out from the names above, for as long as the same view is current.
    memo: dict[Any, Any] = field(default_factory=dict)


@dataclass(eq=False)
class _TreeScan:
    """What is known of each directory: its identity, and the paths of what it holds.

    The lists are replaced when a directory holds something else, never changed.
    """

    directories: dict[str, _DirectoryIdentity | None] = field(default_factory=dict)
    infos: dict[str, os.stat_result] = field(default_factory=dict)
    subdirectories: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, list[str]] = field(default_factory=dict)
    links: dict[str, list[str]] = field(default_factory=dict)
    unlisted: set[str] = field(default_factory=set)
    view: ProjectView | None = None
    # Every directory that was listed again, in order, for another process that follows this scan.
    key: str = field(default_factory=lambda: os.urandom(8).hex())
    relisted: list[str] = field(default_factory=list)
    forgotten: int = 0
    # In that other process: the scan it follows, and how far it has followed it.
    follows: tuple[str, int] | None = None

    def forget(self, directory: str) -> None:
        for known in (self.directories, self.infos, self.subdirectories, self.files, self.links):
            known.pop(directory, None)
        self.unlisted.discard(directory)

    def lost(self, directory: str) -> None:
        """Forget a directory that is not there now, and have the one that held it listed again.

        A folder above the project that is moved away and back hides directories for a moment
        without changing the ones that hold them.
        """
        self.forget(directory)
        parent = os.path.dirname(directory)
        if parent in self.directories and directory in self.subdirectories.get(parent, ()):
            self.directories[parent] = None

    def note_relisted(self, directory: str) -> None:
        self.relisted.append(directory)
        if len(self.relisted) > 20_000:
            self.forgotten += len(self.relisted)
            self.relisted.clear()


def _directory_identity(path: str) -> _DirectoryIdentity | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _identity_can_stand(identity: _DirectoryIdentity) -> bool:
    """Whether a directory with this identity can be trusted to still hold what it held.

    Not while its last change is recent, and never on a filesystem whose change times are coarse
    (FAT and its relatives, which may not record a new entry on the directory at all).
    """
    _device, _inode, modified, changed = identity
    return changed % 1_000_000 != 0 and time.time_ns() - max(modified, changed) >= _SETTLED_NS


def _walk_project_tree(root: Path, start: str, seen: _TreeScan | None = None) -> ProjectTreeViolation | None:
    """Check every entry below ``start``.

    With ``seen``, only ``start`` itself is listed, and what a later check can reuse is recorded there.
    Files under the root's version-control metadata may have several links (see
    ``_VCS_METADATA_DIRECTORIES``); symlinks there must still stay inside the root.
    """
    root_text = os.fspath(root)
    # Windows junctions and other reparse points are not reported as symlinks, so every
    # directory is resolved there. Elsewhere a directory that is not a symlink cannot leave
    # a resolved root, and resolving each one costs a realpath per directory on every call.
    resolve_directories = os.name == "nt"
    pending = [start]
    while pending:
        directory = pending.pop()
        # Taken before listing: a change made while the entries are read shows as a new identity.
        identity = _directory_identity(directory) if seen is not None else None
        if identity is not None and not _identity_can_stand(identity):
            identity = None
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            # Matches os.walk: a directory that cannot be listed contributes no entries.
            if seen is not None:
                seen.forget(directory)
                seen.directories[directory] = None
                seen.subdirectories[directory] = []
                seen.files[directory] = []
                seen.unlisted.add(directory)
            continue
        files: list[str] = []
        subdirectories: list[str] = []
        links: list[str] = []
        in_vcs_metadata = _is_in_vcs_metadata(root_text, directory)
        for entry in entries:
            if entry.is_symlink():
                if not _resolves_inside(entry.path, root):
                    return _tree_violation(root_text, "escaping_link", entry.path)
                links.append(entry.path)
                continue
            try:
                is_directory = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_directory = False
            if is_directory:
                if resolve_directories and not _resolves_inside(entry.path, root):
                    return _tree_violation(root_text, "escaping_link", entry.path)
                subdirectories.append(entry.path)
                continue
            if in_vcs_metadata:
                files.append(entry.path)
                continue
            try:
                # DirEntry.stat() reports st_nlink as zero on Windows, so ask the filesystem there.
                link_count = (
                    _windows_link_count(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False).st_nlink
                )
            except FileNotFoundError:
                # Gone since the directory was listed, as a temporary file is once its writer has put
                # it in place (a run's status file, every second). Nothing is left there to judge.
                continue
            if link_count > 1:
                return _tree_violation(root_text, "multiply_linked", entry.path)
            files.append(entry.path)
        if seen is not None:
            seen.directories[directory] = identity
            seen.subdirectories[directory] = subdirectories
            seen.files[directory] = files
            seen.links.pop(directory, None)
            seen.unlisted.discard(directory)
            if links:
                seen.links[directory] = links
            return None
        pending.extend(reversed(subdirectories))
    return None


def find_project_tree_violation(project_root: Path) -> ProjectTreeViolation | None:
    """Return the first link that leaves ``project_root``, which must already be resolved.

    Entries are visited in name order so the same tree always reports the same entry.
    """
    root = Path(project_root)
    return _walk_project_tree(root, os.fspath(root))


@dataclass
class _Look:
    """What one tool call has seen of the project trees, until the project may have changed."""

    views: dict[str, ProjectView] = field(default_factory=dict)
    # The lstat of every file, where a check of a writer asked for them.
    file_stats: dict[str, dict[str, os.stat_result]] = field(default_factory=dict)
    contained: dict[str, bool] = field(default_factory=dict)


_LOOK: contextvars.ContextVar[_Look | None] = contextvars.ContextVar("gms_mcp_project_look", default=None)


@contextlib.contextmanager
def one_look() -> Iterator[None]:
    """Let everything inside share one pass over the project instead of each making its own.

    The answers are those of the moment of that pass. ``look_again`` ends its use: once a lock is
    held, and whenever the project may have been changed since. A transaction calls it for every
    write it sees.
    """
    token = _LOOK.set(_Look())
    try:
        yield
    finally:
        _LOOK.reset(token)


def look_again() -> None:
    """Have the next question about the project's files answered by a new pass."""
    look = _LOOK.get()
    if look is not None and (look.views or look.contained):
        look.views, look.file_stats, look.contained = {}, {}, {}


_TREE_SCANS: OrderedDict[str, _TreeScan] = OrderedDict()
_TREE_SCANS_LOCK = threading.Lock()
_MAX_TREE_SCANS = 4
# Windows reports neither a directory's change time nor its junctions, so nothing is reused there.
_CAN_REUSE_LISTINGS = os.name != "nt"


def _tree_scan(root_text: str) -> _TreeScan:
    seen = _TREE_SCANS.setdefault(root_text, _TreeScan())
    _TREE_SCANS.move_to_end(root_text)
    while len(_TREE_SCANS) > _MAX_TREE_SCANS:
        _TREE_SCANS.popitem(last=False)
    return seen


def _current_view(root: Path, seen: _TreeScan) -> ProjectView | ProjectTreeViolation:
    """The whole project, listing again only the directories that changed.

    A name can only appear in a directory, or start to mean something else, by changing that
    directory's identity (its change time cannot be set back). So a directory seen before with
    the same identity still holds the same entries, and only the others are listed again.
    """
    root_text = os.fspath(root)
    look = _LOOK.get()
    if look is not None and root_text in look.views:
        return look.views[root_text]
    if seen.view is None or not seen.view.directories:
        changed = [root_text]
    else:
        changed = []
        known, infos, lstat = seen.directories, seen.infos, os.lstat
        for directory, _info in seen.view.directories:
            try:
                info = lstat(directory)
            except OSError:
                changed.append(directory)
                continue
            if known.get(directory) != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns):
                changed.append(directory)
    view = _list_again(root, seen, changed)
    if look is not None and isinstance(view, ProjectView) and view.directories:
        look.views[root_text] = view
    return view


def _list_again(root: Path, seen: _TreeScan, changed: list[str]) -> ProjectView | ProjectTreeViolation:
    """The project's view once these directories, and any that are new in them, have been listed."""
    listings = (seen.subdirectories, seen.files, seen.links)
    same = seen.view is not None
    pending = changed[::-1]
    while pending:
        directory = pending.pop()
        seen.note_relisted(directory)
        before = [listing.get(directory) for listing in listings]
        mode_before = info.st_mode if (info := seen.infos.get(directory)) is not None else None
        was_unlisted = directory in seen.unlisted
        try:
            info = os.lstat(directory)
        except OSError:
            seen.lost(directory)
            same = False
            continue
        if is_link_or_junction(info) or not stat.S_ISDIR(info.st_mode):
            # Something else took the directory's place, and listing a link would list its target.
            seen.lost(directory)
            same = False
            if is_link_or_junction(info) and not _resolves_inside(directory, root):
                return _tree_violation(os.fspath(root), "escaping_link", directory)
            continue
        violation = _walk_project_tree(root, directory, seen)
        if violation is not None:
            return violation
        seen.infos[directory] = info
        for listing, held in zip(listings, before):
            if listing.get(directory) == held:
                if held is not None:
                    listing[directory] = held
            else:
                same = False
        same = same and mode_before == info.st_mode and was_unlisted == (directory in seen.unlisted)
        pending.extend(path for path in seen.subdirectories[directory] if path not in seen.directories)
    if same and seen.view is not None:
        return seen.view
    current: list[tuple[str, os.stat_result]] = []
    pending = [os.fspath(root)]
    while pending:
        directory = pending.pop()
        found = seen.infos.get(directory)
        if found is not None:
            current.append((directory, found))
            pending.extend(seen.subdirectories[directory])
    if len(current) != len(seen.directories):
        for directory in seen.directories.keys() - {directory for directory, _info in current}:
            seen.forget(directory)
    seen.view = ProjectView(current, dict(seen.subdirectories), dict(seen.files), dict(seen.links), bool(seen.unlisted))
    return seen.view


def _directories_below(
    view: ProjectView, start: str, enter: Callable[[str, bool], bool] | None = None
) -> list[tuple[str, os.stat_result]]:
    """The directories from ``start`` down; ``enter(path, at_root)`` says which ones to go into."""
    root_text = view.directories[0][0] if view.directories else start
    if start == root_text and enter is None:
        return view.directories
    infos = view.memo.get("infos")
    if infos is None:
        infos = view.memo["infos"] = dict(view.directories)
    current: list[tuple[str, os.stat_result]] = []
    pending = [start]
    while pending:
        directory = pending.pop()
        info = infos.get(directory)
        if info is None:
            continue
        current.append((directory, info))
        subdirectories = view.subdirectories[directory]
        if enter is not None and subdirectories:
            at_root = directory == root_text
            subdirectories = [path for path in subdirectories if enter(path, at_root)]
        pending.extend(subdirectories)
    return current


def _links_stay_inside(root: Path, view: ProjectView, directories: list[tuple[str, os.stat_result]]) -> bool:
    """Whether every link in these directories still leads into the project, asked anew each time.

    A link's target can move without the link's directory changing. When one leads outside, what is
    known of the project is dropped, so that a full walk judges it.
    """
    if not view.links or all(
        _resolves_inside(link, root) for directory, _info in directories for link in view.links.get(directory, ())
    ):
        return True
    with _TREE_SCANS_LOCK:
        _TREE_SCANS.pop(os.fspath(root), None)
    look_again()
    return False


def listing_to_follow(project_root: Path, follows: tuple[str, int] | None) -> dict[str, Any] | None:
    """What another process needs to know the project's directories as this call has seen them.

    ``follows`` is where that process stood last. None when this call has not looked at them.
    """
    root_text = os.fspath(project_root)
    look = _LOOK.get()
    with _TREE_SCANS_LOCK:
        seen = _TREE_SCANS.get(root_text)
        if look is None or root_text not in look.views or seen is None:
            return None
        end = seen.forgotten + len(seen.relisted)
        told: dict[str, Any] = {"scan": seen.key, "end": end, "contained": look.contained.get(root_text)}
        if follows is not None and follows[0] == seen.key and follows[1] >= seen.forgotten:
            told["start"] = follows[1]
            told["relisted"] = list(dict.fromkeys(seen.relisted[follows[1] - seen.forgotten :]))
        return told


def follow_listing(project_root: Path, told: dict[str, Any]) -> None:
    """Start this look from what the other process saw, listing only the directories it listed again."""
    root = Path(project_root).resolve()
    root_text = os.fspath(root)
    look = _LOOK.get()
    if look is None or not _CAN_REUSE_LISTINGS:
        return
    with _TREE_SCANS_LOCK:
        seen = _tree_scan(root_text)
        if seen.view is not None and seen.follows == (told["scan"], told.get("start")):
            view = _list_again(root, seen, [path for path in told["relisted"] if path in seen.directories])
        else:
            view = _current_view(root, seen)
        if isinstance(view, ProjectTreeViolation):
            del _TREE_SCANS[root_text]
            return
        seen.follows = (told["scan"], told["end"])
        look.views[root_text] = view
        if told["contained"] is not None:
            look.contained[root_text] = told["contained"]


def _refuse_personal_folder(root: Path) -> None:
    """Refuse to walk the home folder, or a folder above it, unless a project file sits right there.

    A command started from the wrong folder would otherwise list everything a person owns, which can
    take hours and make a cloud drive download what it only keeps online.
    """
    home = os.path.realpath(os.path.expanduser("~"))
    folder = os.path.realpath(root)
    if (home == folder or home.startswith(os.path.join(folder, ""))) and not any(root.glob("*.yyp")):
        raise ValidationError("Invalid project root: this folder holds a home folder and no .yyp file")


def keep_project_listing(project_root: Path) -> None:
    """Start the listing that every later scan of the project in this process brings up to date."""
    root = Path(project_root).resolve()
    _refuse_personal_folder(root)
    if _CAN_REUSE_LISTINGS and os.fspath(root) not in _TREE_SCANS and root.is_dir():
        _find_tree_violation_reusing(root, reading=True)


def _find_tree_violation_reusing(root: Path, *, reading: bool) -> ProjectTreeViolation | None:
    """``find_project_tree_violation``, listing again only the directories that changed.

    Known links inside the project are resolved every time, since their targets can move. The one
    thing a directory cannot show is a second name given to a project file from *outside* the
    project. It exposes nothing to a reader; for a writer, every file's link count is asked again.
    """
    root_text = os.fspath(root)
    look = _LOOK.get()
    with _TREE_SCANS_LOCK:
        seen = _tree_scan(root_text)
        view = _current_view(root, seen)
        if (
            isinstance(view, ProjectView)
            and all(_resolves_inside(link, root) for links in view.links.values() for link in links)
            and (reading or _every_file_has_one_name(root_text, view, look))
        ):
            return None
        del _TREE_SCANS[root_text]
    look_again()
    # Report what a full walk reports first, however the violation was noticed. One that has gone
    # again in the meantime is a project being changed, which the full walk has then judged.
    return find_project_tree_violation(root)


def _every_file_has_one_name(root_text: str, view: ProjectView, look: _Look | None) -> bool:
    lstat, stats = os.lstat, {}
    for directory, _info in view.directories:
        if _is_in_vcs_metadata(root_text, directory):
            continue
        for path in view.files[directory]:
            try:
                info = lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                continue  # Gone since its directory was listed; nothing is left there to judge.
            if info.st_nlink > 1 or stat.S_ISLNK(info.st_mode):
                return False
            stats[path] = info
    if look is not None:
        look.file_stats[root_text] = stats
    return True


def project_tree_entries(
    project_root: Path, skip_at_root: frozenset[str] = frozenset()
) -> list[tuple[str, str, os.stat_result]] | None:
    """(project-relative POSIX path, full path, lstat) of everything in a project already checked here.

    None when this process has not checked the project, or when it holds a link that a full walk
    has to judge. ``skip_at_root`` names entries of the project folder itself to leave out.
    """
    root_text = os.fspath(project_root)
    prefix = len(root_text.rstrip("/")) + 1
    with _TREE_SCANS_LOCK:
        seen = _TREE_SCANS.get(root_text) if _CAN_REUSE_LISTINGS else None
        if seen is None:
            return None
        view = _current_view(project_root, seen)
        if isinstance(view, ProjectTreeViolation):
            del _TREE_SCANS[root_text]
            return None
    directories = _directories_below(
        view, root_text, lambda path, at_root: not (at_root and path[prefix:] in skip_at_root)
    )
    if not _links_stay_inside(project_root, view, directories):
        return None
    look = _LOOK.get()
    known = look.file_stats.get(root_text, {}) if look is not None else {}
    entries = [(directory[prefix:], directory, info) for directory, info in directories[1:]]
    for directory, _info in directories:
        for path in (*view.files[directory], *view.links.get(directory, ())):
            if directory == root_text and path[prefix:] in skip_at_root:
                continue
            info = known.get(path)
            if info is None:
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
            entries.append((path[prefix:], path, info))
    return entries


def current_project_view(project_root: Path) -> ProjectView | None:
    """The project's directories now, or at the last look; None when they are not known here."""
    root_text = os.fspath(project_root)
    with _TREE_SCANS_LOCK:
        seen = _TREE_SCANS.get(root_text) if _CAN_REUSE_LISTINGS else None
        view = _current_view(project_root, seen) if seen is not None else None
        if isinstance(view, ProjectTreeViolation):
            del _TREE_SCANS[root_text]
    return view if isinstance(view, ProjectView) else None


def paths_that_may_differ(before: ProjectView, after: ProjectView) -> set[str]:
    """Full paths of the directories and names that one view of the project has and the other has not."""
    if before is after:
        return set()
    old, new = dict(before.directories), dict(after.directories)
    paths = {path for path in old.keys() | new.keys() if (known := old.get(path)) is None or known is not new.get(path)}
    for listing in ("subdirectories", "files", "links"):
        held_before, held_after = getattr(before, listing), getattr(after, listing)
        for directory in held_before.keys() | held_after.keys():
            was, now = held_before.get(directory), held_after.get(directory)
            if was is not now:
                paths.update(set(was or ()) ^ set(now or ()))
    return paths


def _windows_link_count(path: str, *, patience_seconds: float = 0.5) -> int:
    """How many names a file has, waiting out the moment in which it is being replaced.

    Windows refuses to look at a file while another process is replacing or deleting it. That
    lasts as long as the replacement does, so the question is asked again for a short while; a
    file that then turns out to be gone raises FileNotFoundError like any other vanished entry,
    and one that stays out of reach still fails the check.
    """
    deadline = time.monotonic() + patience_seconds
    while True:
        try:
            return os.stat(path).st_nlink
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def assert_project_tree_contained(project_root: Path, *, reading: bool = False) -> Path:
    """Reject a project containing any symlink whose target leaves the project.

    ``reading`` is for a caller that will not write, or whose transaction checks again once it holds
    the project lock: files whose directory is unchanged are not looked at one by one.
    """
    root = Path(project_root).resolve(strict=True)
    if not root.is_dir():
        raise ValidationError("Invalid project root: expected a directory")
    look = _LOOK.get()
    if look is not None and (os.fspath(root) in look.contained and (reading or not look.contained[os.fspath(root)])):
        view = look.views.get(os.fspath(root))
        if view is None or _links_stay_inside(root, view, view.directories):
            return root
    _refuse_personal_folder(root)

    found = (
        _find_tree_violation_reusing(root, reading=reading)
        if _CAN_REUSE_LISTINGS
        else find_project_tree_violation(root)
    )
    if found is not None:
        raise ValidationError(found.message)
    if look is not None:
        look.contained[os.fspath(root)] = reading
    return root


def is_hidden(name: str, _at_root: bool = False) -> bool:
    return name.startswith(".")


def _plain_subdir(root: Path, below: str) -> str | None:
    """Return ``root/below`` when every component below ``root`` is an unlinked directory, else None."""
    normalized = below.replace("\\", "/")
    if normalized.startswith("/") or "\x00" in normalized:
        return None
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if ".." in parts:
        return None
    current = os.fspath(root)
    for part in parts:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            return None
        if is_link_or_junction(info) or not stat.S_ISDIR(info.st_mode):
            return None
    return current


def _listed_project_files(
    project_root: Path, suffixes: tuple[str, ...], below: str, skip: Callable[[str, bool], bool] | frozenset[str] | None
) -> list[str] | None:
    """``project_files`` from the listings of a project already checked in this process, else None."""
    root_text = os.path.abspath(project_root)
    prefix = len(root_text.rstrip("/")) + 1
    start = os.path.join(root_text, below) if below else root_text
    view = current_project_view(Path(root_text))
    if view is None or start not in view.subdirectories:
        return None
    # A function that is made anew for every call would never be found again.
    lasting = skip is None or isinstance(skip, frozenset) or "<" not in skip.__qualname__
    key = ("files", suffixes, below, skip) if lasting else None
    if key is not None and key in view.memo:
        return list(view.memo[key])

    def enter(path: str, at_root: bool) -> bool:
        name = path[path.rindex("/") + 1 :]
        return skip is None or not (name in skip if isinstance(skip, frozenset) else skip(name, at_root))

    directories = _directories_below(view, start, enter if skip is not None else None)
    if not _links_stay_inside(Path(root_text), view, directories):
        return None
    found = [
        path[prefix:]
        for directory, _info in directories
        for path in view.files[directory]
        if not suffixes or path.endswith(suffixes)
    ]
    linked = [
        path[prefix:]
        for directory, _info in directories
        for path in view.links.get(directory, ())
        if (not suffixes or path.endswith(suffixes)) and os.path.isfile(path)
    ]
    found += linked
    found.sort(key=lambda relative: relative.split("/"))
    if key is not None and not view.links:
        view.memo[key] = tuple(found)
    return found


def listed_plain_files(project_root: Path, skip: Callable[[str, bool], bool]) -> tuple[frozenset[str], bool] | None:
    """The regular files that no link leads to, and whether there are links as well.

    None when this process has no listing of the project to bring up to date.
    """
    root_text = os.fspath(project_root)
    prefix = len(root_text.rstrip("/")) + 1
    view = current_project_view(project_root)
    if view is None:
        return None
    key = ("plain", skip) if "<" not in skip.__qualname__ else None
    if key is not None and key in view.memo:
        return view.memo[key]
    directories = _directories_below(
        view, root_text, lambda path, at_root: not skip(path[path.rindex("/") + 1 :], at_root)
    )
    files = frozenset(path[prefix:] for directory, _info in directories for path in view.files[directory])
    answer = files, any(directory in view.links for directory, _info in directories)
    if key is not None:
        view.memo[key] = answer
    return answer


def project_files(
    project_root: Path,
    suffixes: tuple[str, ...] = (),
    *,
    below: str = "",
    skip: Callable[[str, bool], bool] | frozenset[str] | None = None,
) -> list[str]:
    """Project-relative POSIX paths of the files under ``project_root/below`` ending in ``suffixes``.

    One listing per directory, in the order ``sorted(Path)`` gives, without entering linked
    directories or returning symlinks that escape ``project_root``. ``skip`` names the directories
    that are not entered at all: a set of names, or ``skip(name, at_root)``.
    """
    resolved_root = Path(project_root).resolve()
    if below and _plain_subdir(resolved_root, below) is None:
        return []
    listed = _listed_project_files(project_root, suffixes, below, skip)
    if listed is not None:
        return listed
    _refuse_personal_folder(resolved_root)
    root_text = os.fspath(project_root)
    windows = os.name == "nt"
    found: list[tuple[list[str], str]] = []
    pending = [below]
    while pending:
        prefix = pending.pop()
        try:
            with os.scandir(os.path.join(root_text, prefix) if prefix else root_text) as scan:
                for entry in scan:
                    name = entry.name
                    relative = f"{prefix}/{name}" if prefix else name
                    if entry.is_symlink():
                        if (
                            (not suffixes or (name.lower() if windows else name).endswith(suffixes))
                            and _resolves_inside(entry.path, resolved_root)
                            and entry.is_file()
                        ):
                            found.append((relative.split("/"), relative))
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if windows and not _resolves_inside(entry.path, resolved_root):
                            continue
                        if skip is None or not (
                            name in skip if isinstance(skip, frozenset) else skip(name, not prefix)
                        ):
                            pending.append(relative)
                    elif (not suffixes or (name.lower() if windows else name).endswith(suffixes)) and entry.is_file():
                        found.append((relative.split("/"), relative))
        except OSError:
            continue
    found.sort()
    return [relative for _parts, relative in found]


def validate_git_ref(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-") or "\x00" in ref:
        raise ValidationError("Invalid ref: expected a commit, branch or tag, never an option")
    return ref


def private_directory(path: Path) -> Path:
    """Create a private directory without trusting symlinked or foreign-owned parents."""
    path = Path(os.path.abspath(path.expanduser()))
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        current = current.parent
    for parent in [current, *current.parents]:
        info = parent.lstat()
        if os.name == "nt":
            from .windows_security import windows_path_trust_issue

            if getattr(info, "st_file_attributes", 0) & 0x400 or windows_path_trust_issue(parent, ancestor=True):
                raise ValidationError(f"Unsafe private directory parent: {parent}")
        elif hasattr(os, "getuid"):
            # Root-owned links such as macOS /var and /tmp can only be replaced by root.
            trusted_link = stat.S_ISLNK(info.st_mode) and info.st_uid == 0
            if (stat.S_ISLNK(info.st_mode) and not trusted_link) or info.st_uid not in {0, os.getuid()}:
                raise ValidationError(f"Unsafe private directory parent: {parent}")
            if trusted_link:
                info = parent.stat()
            if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                raise ValidationError(f"Replaceable private directory parent: {parent}")
        elif stat.S_ISLNK(info.st_mode):
            raise ValidationError(f"Unsafe private directory parent: {parent}")
    for directory in reversed(missing):
        if os.name == "nt":
            from .windows_security import create_private_directory

            try:
                create_private_directory(directory)
            except (AttributeError, OSError, ValueError) as exc:
                raise ValidationError(f"Cannot create private directory: {directory}") from exc
        else:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
            raise ValidationError(f"Unsafe private directory parent: {directory}")
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        or (os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077)
    ):
        raise ValidationError(f"Private directory must be owned by this user with mode 0700: {path}")
    if os.name == "nt":
        from .windows_security import windows_path_trust_issue

        if issue := windows_path_trust_issue(path, private=True):
            raise ValidationError(f"Unsafe private directory: {path}: {issue}")
    return path


def project_file_path(path: Any, *, project_root: Path, kind: str = "metadata path") -> Path:
    target = project_relative_path(path, project_root=project_root, kind=kind)
    if not target.is_file():
        raise ValidationError(f"Invalid {kind}: expected a regular file")
    return target
