"""Project-wide direct calls, diagnostics and source-preserving GML refactors."""

from __future__ import annotations

import difflib
import hashlib
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..gml_reserved import GML_BUILTIN_IDENTIFIERS, GML_KEYWORDS, gml_reserved_name_reason
from ..path_safety import project_relative_path
from ..utils import atomic_write_bytes, find_yyp, load_json_loose
from .index import GMLIndex
from .source import Function, IDENTIFIER, Source

Result = dict[str, Any]


def _identifier(name: str) -> None:
    if not IDENTIFIER.fullmatch(name) or gml_reserved_name_reason(name):
        raise ValueError(f"Expected a non-reserved GML identifier, got {name!r}.")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _page(items: list[Result], offset: int, limit: int) -> Result:
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("Use offset >= 0 and limit between 1 and 500.")
    return {"ok": True, "count": len(items), "next_offset": offset + limit if offset + limit < len(items) else None}


def _path(root: Path, name: str) -> Path:
    path = project_relative_path(name, project_root=root, kind="GML source")
    if path != root / name or path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError(f"Cannot use linked or missing GML source: {name}")
    return path


def _read(root: Path, name: str) -> str:
    try:
        return _path(root, name).read_bytes().decode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{name} is not valid UTF-8.") from exc


def _assets(project: Path) -> set[str]:
    metadata = load_json_loose(project, for_writing=False)
    if metadata is None:
        raise ValueError("Cannot read project metadata.")
    return {
        item["id"]["name"]
        for item in metadata.get("resources", [])
        if isinstance(item, dict) and isinstance(item.get("id"), dict) and item["id"].get("name")
    }


def reference_guard(root: Path, names: list[str], skip: set[str]) -> dict[str, str]:
    """Detect callers and collisions added outside a reversible change's file set."""
    pattern = re.compile(r"\b(?:" + "|".join(map(re.escape, names)) + r")\b")
    versions = {}
    for path in GMLIndex(root).source_files().keys() - skip:
        text = _read(root, path)
        if pattern.search(text):
            versions[path] = _digest(text)
    project = find_yyp(root)
    if project.name not in skip:
        versions[project.name] = _digest(str(sorted(_assets(project).intersection(names))))
    return versions


class Project:
    def __init__(self, root: Path):
        self.root = root
        self.files = {name: Source(name, _read(root, name)) for name in sorted(GMLIndex(root).source_files())}
        self.definitions: dict[str, list[tuple[Source, int]]] = defaultdict(list)
        for source in self.files.values():
            for i, (name, kind) in source.declarations.items():
                if kind in ("function", "constructor") and source.scope[i].parent is not source.root:
                    continue
                self.definitions[name].append((source, i))
        self.assets = _assets(find_yyp(root))

    def _source(self, path: str) -> Source:
        if path not in self.files:
            raise ValueError("Choose an existing project-relative GML file.")
        return self.files[path]

    def _function(self, name: str, path: str, line: int | None) -> tuple[Source, Function]:
        sources = [self._source(path)] if path else self.files.values()
        matches = [
            (src, fn)
            for src in sources
            for fn in src.functions.values()
            if fn.name == name and name and (line is None or src.at(fn.start)["line"] == line)
        ]
        if not matches:
            raise ValueError("Function not found. Check its name, file_path and line.")
        if len(matches) > 1:
            places = ", ".join(f"{s.path}:{s.at(f.start)['line']}" for s, f in matches[:6])
            raise ValueError(f"Ambiguous function. Specify file_path and line. Matches: {places}")
        return matches[0]

    def read(self, name: str, path: str, line: int | None) -> Result:
        src, fn = self._function(name, path, line)
        start, end = src.span(fn)
        code = src.text[start:end]
        return {
            "ok": True,
            **src.at(fn.start),
            "end_line": src.at(fn.end)["line"],
            "name": name,
            "parameters": fn.parameters,
            "constructor": fn.constructor,
            "code": code,
            "sha256": _digest(code),
        }

    def graph(self, name: str, direction: str, depth: int, offset: int, limit: int) -> Result:
        if not 1 <= depth <= 8 or direction not in ("callers", "callees", "both"):
            raise ValueError("Use callers, callees or both and a depth from 1 to 8.")
        edges = []
        for src in self.files.values():
            for i, target in src.calls():
                if target in GML_KEYWORDS:
                    continue
                fn = src.scope[i]
                if fn is src.root:
                    caller = src.path
                elif fn.named and fn.parent is src.root:
                    caller = fn.name
                else:
                    # A method or nested declaration can share a global function's name.
                    location = src.at(fn.start)
                    caller = f"{src.path}:{location['line']}:{location['column']}"
                definitions = self.definitions.get(target, [])
                resolution = (
                    "project"
                    if len(definitions) == 1
                    else "ambiguous"
                    if definitions
                    else "builtin"
                    if target in GML_BUILTIN_IDENTIFIERS
                    else "unresolved"
                )
                edges.append({**src.at(i), "caller": caller, "callee": target, "resolution": resolution})
        matches: dict[int, Result] = {}
        if len(self.definitions.get(name, [])) > 1:
            raise ValueError("Multiple definitions of the requested symbol.")
        if not name or (
            name not in self.definitions
            and name not in self.files
            and not any(name in (e["caller"], e["callee"]) for e in edges)
        ):
            raise ValueError("Unknown function or event path.")
        for side, other in (("caller", "callee"), ("callee", "caller")):
            if direction not in ("both", other + "s"):
                continue
            frontier = {name}
            seen = set()
            for level in range(1, depth + 1):
                seen.update(frontier)
                next_nodes = set()
                for index, e in enumerate(edges):
                    if e[side] in frontier:
                        if index not in matches or matches[index]["depth"] > level:
                            matches[index] = {**e, "depth": level}
                        if e["resolution"] != "ambiguous":
                            next_nodes.add(e[other])
                frontier = next_nodes - seen
                if not frontier:
                    break
        selected = sorted(matches.values(), key=lambda e: (e["depth"], e["file"], e["line"], e["column"]))
        return {**_page(selected, offset, limit), "edges": selected[offset : offset + limit]}

    def analyze(self, path: str, offset: int, limit: int) -> Result:
        if path:
            self._source(path)
        issues = []
        used = set()
        known = set(self.definitions) | GML_BUILTIN_IDENTIFIERS | GML_KEYWORDS | self.assets
        for src in self.files.values():
            issues.extend(src.issues)
            for i, word in enumerate(src.words):
                if word in self.definitions and src.global_use(i):
                    if word != src.scope[i].name:
                        used.add(word)
                    if src.word(i + 1) == "." and any(
                        s.declarations[j][1] == "enum" for s, j in self.definitions[word]
                    ):
                        member = word + "." + src.word(i + 2)
                        if member not in self.definitions:
                            issues.append({**src.at(i), "kind": "unknown_enum_value", "symbol": member})
            for i, name in src.calls():
                if name not in known:
                    issues.append({**src.at(i), "kind": "unresolved_call", "symbol": name})
                elif len(self.definitions.get(name, [])) == 1:
                    owner, j = self.definitions[name][0]
                    if owner.declarations[j][1] in ("function", "constructor"):
                        fn = owner.functions[j - 1]
                        argc = sum(1 for _ in src.parts(i + 1))
                        minimum = sum("=" not in p for p in fn.parameters)
                        if argc < minimum:
                            issues.append(
                                {
                                    **src.at(i),
                                    "kind": "possible_missing_argument",
                                    "symbol": name,
                                    "given": argc,
                                    "expected": minimum,
                                }
                            )
        for name, defs in self.definitions.items():
            for src, i in defs:
                if len(defs) > 1:
                    issues.append({**src.at(i), "kind": "duplicate_definition", "symbol": name})
                elif name not in used and src.declarations[i][1] in ("function", "constructor"):
                    issues.append({**src.at(i), "kind": "possibly_unused", "symbol": name})
        issues = sorted(
            (issue for issue in issues if not path or issue["file"] == path),
            key=lambda d: (d["file"], d["line"], d["column"], d["kind"]),
        )
        return {
            **_page(issues, offset, limit),
            "issues": issues[offset : offset + limit],
            "files_scanned": len(self.files),
        }

    def _available(self, name: str) -> None:
        _identifier(name)
        if name in self.definitions or name in self.assets:
            raise ValueError(f"{name} already names a symbol or asset.")

    def _publish(self, edits: dict[str, str], dry_run: bool) -> Result:
        files = []
        budget = 32000
        for path, new in edits.items():
            if path.startswith("extensions/"):
                raise ValueError(f"Refusing to modify extension code in {path}.")
            source = self.files[path]
            Source(path, new).check()
            delta = "\n".join(
                difflib.unified_diff(source.text.splitlines(), new.splitlines(), "a/" + path, "b/" + path, lineterm="")
            )
            files.append({"file": path, "diff": delta[:budget], "truncated": len(delta) > budget})
            budget = max(0, budget - len(delta))
        if not dry_run:
            for path, new in edits.items():
                target = _path(self.root, path)
                if _read(self.root, path) != self.files[path].text:
                    raise ValueError(f"{path} changed during the edit. Preview again.")
                atomic_write_bytes(target, new.encode("utf-8"))
        return {"ok": True, "dry_run": dry_run, "files": files}

    def edit(
        self, action: str, name: str, path: str, line: int | None, code: str, expected_sha256: str, dry_run: bool
    ) -> Result:
        _identifier(name)
        if action == "insert":
            self._available(name)
            src = self._source(path)
            if expected_sha256 or line is not None:
                raise ValueError("Insert appends to the file. Omit line and expected_sha256.")
            start = end = len(src.text)
        elif action in ("replace", "remove"):
            src, fn = self._function(name, path, line)
            if not fn.named:
                raise ValueError("Only named function declarations can be changed.")
            start, end = src.span(fn)
            if expected_sha256 and _digest(src.text[start:end]) != expected_sha256:
                raise ValueError("Function changed since it was read.")
        else:
            raise ValueError("Use insert, replace or remove.")
        src.check()
        if action == "remove":
            if code:
                raise ValueError("Omit code for remove.")
            for other in self.files.values():
                other.check()
                if any(re.search(r"\b" + re.escape(name) + r"\b", t) for t in other.templates) or any(
                    word == name
                    and (other.global_use(i) or (fn.parent is not src.root and other is src and not other.is_member(i)))
                    and not (other is src and start <= other.offsets[i] < end)
                    for i, word in enumerate(other.words)
                ):
                    raise ValueError(f"{name} is still referenced in {other.path}.")
            replacement = ""
        else:
            replacement = code.strip()
            fragment = Source(path, replacement)
            fragment.check()
            fn = fragment.functions.get(0)
            if (
                not fn
                or not fn.named
                or fn.name != name
                or fn.start != 0
                or fn.end != len(fragment.words) - 1
                or fragment.span(fn) != (0, len(replacement))
            ):
                raise ValueError("Supply exactly one full named function with the requested name.")
            newline = "\r\n" if "\r\n" in src.text else "\n"
            replacement = replacement.replace("\r\n", "\n").replace("\n", newline)
            if action == "insert":
                prefix = newline if src.text and not src.text.endswith("\n") else ""
                replacement = prefix + replacement + newline
        new = src.text[:start] + replacement + src.text[end:]
        if new == src.text:
            raise ValueError("No change to this function.")
        return self._publish({src.path: new}, dry_run)

    def rename(self, name: str, new_name: str, dry_run: bool) -> Result:
        definitions = self.definitions.get(name, [])
        if len(definitions) != 1:
            raise ValueError("Rename requires exactly one project definition.")
        owner, position = definitions[0]
        kind = owner.declarations[position][1]
        enum, _, member = name.partition(".")
        _identifier(new_name)
        if member:
            if enum + "." + new_name in self.definitions or len(self.definitions[enum]) != 1:
                raise ValueError("Enum member collision or ambiguous enum.")
        else:
            self._available(new_name)
        if not member and owner.root.shadows(new_name):
            raise ValueError(f"{new_name} conflicts with a local declaration in {owner.path}.")
        if kind in ("function", "constructor") and owner.path.startswith(("objects/", "rooms/")):
            raise ValueError("Event-local functions cannot be renamed project-wide.")
        edits = {}
        counts = 0
        for src in self.files.values():
            src.check()
            if any(
                re.search(r"\b(?:" + re.escape(member or name) + "|" + re.escape(new_name) + r")\b", t)
                for t in src.templates
            ):
                raise ValueError(f"Check interpolated strings in {src.path} before renaming.")
            positions = []
            for i, word in enumerate(src.words):
                if src is owner and i == position:
                    positions.append(i)
                    continue
                if member:
                    if src.enum_values.get(i) == name or (
                        word == member and src.word(i - 1) == "." and src.word(i - 2) == enum and src.global_use(i - 2)
                    ):
                        positions.append(i)
                    continue
                global_member = kind == "globalvar" and src.word(i - 1) == "." and src.word(i - 2) == "global"
                if word == new_name and (global_member or src.global_use(i)):
                    raise ValueError(f"Existing use of {new_name} in {src.path}.")
                if word != name:
                    continue
                if not global_member and not src.global_use(i):
                    continue
                if not global_member and src.scope[i].shadows(new_name):
                    raise ValueError(f"{new_name} would be shadowed in {src.path}.")
                if kind in ("function", "constructor") and (
                    src.word(i + 1) in ("=", ":=", "++", "--")
                    or src.word(i - 1) in ("++", "--")
                    or (src.word(i + 1) in ("+", "-", "*", "/", "%", "&", "|", "^", "?") and src.word(i + 2) == "=")
                ):
                    raise ValueError(f"Ambiguous assignment to {name} in {src.path}.")
                positions.append(i)
            if positions:
                chunks = []
                start = 0
                for i in positions:
                    offset = src.offsets[i]
                    chunks.extend([src.text[start:offset], new_name])
                    start = offset + len(member or name)
                edits[src.path] = "".join(chunks) + src.text[start:]
                counts += len(positions)
        return {**self._publish(edits, dry_run), "occurrences": counts}
