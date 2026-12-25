"""GML file scanner for extracting symbols and references."""

import re
from collections import Counter
from pathlib import Path
from typing import Dict, Iterator, List, Tuple, Optional

from .symbols import Symbol, SymbolKind, SymbolLocation, SymbolReference


# Everything whose text is not code. Each branch starts with a plain character, which lets the
# regex engine skip ordinary code at full speed.
_NOT_CODE = re.compile(
    r"""//[^\n]*
    |/\*(?:.*?\*/|.*)
    |\#(?:end)?region[^\n]*
    |@"([^"]*)"?
    |@'([^']*)'?
    |"([^"\\\n]*(?:\\.?[^"\\\n]*)*)"?
    |'([^'\\\n]*(?:\\.?[^'\\\n]*)*)'?""",
    re.VERBOSE | re.DOTALL,
)
_NOT_NEWLINE = re.compile(r"[^\n]")
_CONSTRUCTOR = re.compile(r"\s*(?::\s*\w+\s*\([^)]*\)\s*)?constructor\b")


_WORDS = re.compile(r"\w+")
# In plain ASCII text the same words, found several times faster by blanking everything between them.
_WORDS_ONLY = bytes(code if code < 128 and _WORDS.fullmatch(chr(code)) else 32 for code in range(256))
_WORD_START = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_OPENING_BRACKET = re.compile(r"[(\[{]")
_DOC_START = re.compile(r"/(?://|\*\*)")


class _LineNumbers:
    """The line number of each of a text's offsets, asked for in ascending order."""

    def __init__(self, text: str):
        self._text = text
        self._line = 1
        self.line_start = 0

    def __call__(self, offset: int) -> int:
        passed = self._text.count("\n", self.line_start, offset)
        if passed:
            self._line += passed
            self.line_start = self._text.rfind("\n", self.line_start, offset) + 1
        return self._line


class GMLScanner:
    """Scans GML files to extract symbol definitions and references."""

    # Regex patterns for symbol detection. The indentation part stays on one line: letting it run
    # on over blank lines finds nothing more and is quadratic in a long comment, which is blank here.
    PATTERNS = {
        # function name(args) { or function name(args) constructor {
        "function": re.compile(r"^[^\S\n]*function\s+(\w+)\s*\(", re.MULTILINE),
        # enum EnumName { VALUE1, VALUE2 }
        "enum": re.compile(r"^[^\S\n]*enum\s+(\w+)\s*\{([^}]*)\}", re.MULTILINE | re.DOTALL),
        # #macro NAME value
        "macro": re.compile(r"^[^\S\n]*#macro\s+(\w+)\s+(.+?)$", re.MULTILINE),
        # globalvar name;
        "globalvar": re.compile(r"^[^\S\n]*globalvar\s+(\w+)\s*;", re.MULTILINE),
    }

    # Built-in GML functions and constants to exclude from references
    # This is a minimal set - could be expanded
    BUILTINS = {
        "if",
        "else",
        "while",
        "for",
        "do",
        "until",
        "repeat",
        "switch",
        "case",
        "default",
        "break",
        "continue",
        "return",
        "exit",
        "with",
        "var",
        "globalvar",
        "enum",
        "function",
        "constructor",
        "new",
        "true",
        "false",
        "undefined",
        "noone",
        "all",
        "self",
        "other",
        "global",
        "local",
        "static",
        "try",
        "catch",
        "finally",
        "throw",
        "and",
        "or",
        "not",
        "xor",
        "mod",
        "div",
    }

    def __init__(self):
        self.symbols: List[Symbol] = []
        self.references: List[SymbolReference] = []

    @staticmethod
    def mask_comments_and_strings(content: str) -> str:
        """Blank out comments and string literals, keeping every offset and newline.

        Each masked character becomes a space (newlines are kept), so match
        positions and line numbers in the masked text equal those in the source.
        String quotes are kept so literals still read as empty strings.
        Handles ``//`` and ``/* */`` comments, ``#region``/``#endregion`` labels, "..." strings with escapes,
        GML verbatim strings (@"..." / @'...') and multi-line template strings
        ($"...") without interpolation analysis.
        """
        masked: List[str] = []
        keep = masked.append
        copied = 0
        position: Optional[int] = 0
        while position is not None:
            matches = _NOT_CODE.finditer(content, position)
            position = None
            for match in matches:
                # The text of a string is the group that matched; a comment or label is blanked whole.
                group = match.lastindex
                start, end = match.span(group or 0)
                if group is None and content[start] == "#":
                    # A region's label is free text, like a comment: its words are not references.
                    if content[content.rfind("\n", 0, start) + 1 : start].strip():
                        position = start + 1
                        break
                text = content[start:end]
                keep(content[copied:start])
                keep(_NOT_NEWLINE.sub(" ", text) if "\n" in text else " " * (end - start))
                copied = end
        keep(content[copied:])
        return "".join(masked)

    @staticmethod
    def split_parameters(params_str: str, source: Optional[str] = None) -> List[str]:
        """Split a parameter list on top-level commas only.

        ``params_str`` should be masked text (see ``mask_comments_and_strings``);
        pieces are cut from ``source`` (the unmasked text at the same offsets) when
        given. Default values may contain calls, arrays, structs or strings
        (``a = max(1, 2), b = "x,y"``); only top-level commas separate parameters.
        """
        source = params_str if source is None else source
        params: List[str] = []
        start = 0
        if _OPENING_BRACKET.search(params_str) is None:
            while (index := params_str.find(",", start)) != -1:
                params.append(source[start:index].strip())
                start = index + 1
            params.append(source[start:].strip())
            return [p for p in params if p]
        depth = 0
        for index, ch in enumerate(params_str):
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                params.append(source[start:index].strip())
                start = index + 1
        params.append(source[start:].strip())
        return [p for p in params if p]

    @staticmethod
    def _balanced_close(text: str, open_index: int) -> int:
        """Return the index of the bracket closing ``text[open_index]``, or -1."""
        pairs = {"(": ")", "[": "]", "{": "}"}
        closing = text.find(pairs[text[open_index]], open_index + 1)
        if closing == -1 or _OPENING_BRACKET.search(text, open_index + 1, closing) is None:
            return closing
        stack = [pairs[text[open_index]]]
        for index in range(open_index + 1, len(text)):
            ch = text[index]
            if ch in pairs:
                stack.append(pairs[ch])
            elif stack and ch == stack[-1]:
                stack.pop()
                if not stack:
                    return index
        return -1

    def scan_content(self, content: str, file_path: Path) -> Tuple[List[Symbol], List[SymbolReference]]:
        """Scan provided GML content for symbols and references."""
        masked = self.scan_definitions(content, file_path)
        self._scan_references(masked, file_path, content.split("\n"))
        return self.symbols, self.references

    def scan_definitions(self, content: str, file_path: Path) -> str:
        """Find what ``content`` defines, leaving it in ``symbols``; return the masked text."""
        self.symbols = []
        self.references = []

        # Symbol and reference scans run on masked text so comments and strings
        # cannot produce symbols; offsets stay aligned with ``content``.
        masked = self.mask_comments_and_strings(content)

        # Most files define nothing, so each kind is looked for only where its keyword appears.
        if "function" in masked:
            # Doc comments come from the real text
            self._scan_functions(masked, file_path, self._extract_doc_comments(content), content)
        if "enum" in masked:
            self._scan_enums(masked, file_path)
        if "#macro" in masked:
            self._scan_macros(masked, file_path)
        if "globalvar" in masked:
            self._scan_globalvars(masked, file_path)

        return masked

    def scan_file(self, file_path: Path) -> Tuple[List[Symbol], List[SymbolReference]]:
        """Scan a single GML file for symbols and references.

        Args:
            file_path: Path to the GML file

        Returns:
            Tuple of (symbols found, references found)
        """
        self.symbols = []
        self.references = []

        try:
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return [], []

        return self.scan_content(content, file_path)

    def _extract_doc_comments(self, content: str) -> Dict[int, str]:
        """Extract JSDoc-style comments that precede functions.

        Returns dict mapping line number -> doc comment text
        """
        doc_comments: Dict[int, str] = {}
        if "///" not in content and "/**" not in content:
            return doc_comments
        line_of = _LineNumbers(content)
        position = 0
        while (match := _DOC_START.search(content, position)) is not None:
            index = line_of(match.start()) - 1
            line_start: int = line_of.line_start
            if content[line_start : match.start()].strip():
                # Something comes before it on its line.
                position = content.find("\n", match.end()) + 1 or len(content)
                continue
            current_doc = []
            while True:
                line_end = content.find("\n", line_start)
                stripped = content[line_start : line_end if line_end != -1 else len(content)].strip()
                if stripped.startswith(("///", "/**")):
                    current_doc.append(stripped.lstrip("/*").strip())
                elif stripped.startswith(("*", "//")):
                    current_doc.append(stripped.lstrip("*/").strip())
                else:
                    # Store doc comment for the next non-empty line
                    doc_comments[index] = "\n".join(current_doc)
                    break
                if line_end == -1:
                    return doc_comments
                index += 1
                line_start = line_end + 1
            position = line_start
        return doc_comments

    def _line_starts_with(self, pattern: str, keyword: str, content: str) -> Iterator[re.Match[str]]:
        """What ``finditer`` finds, trying only the lines whose first word is the pattern's keyword."""
        prog = self.PATTERNS[pattern]
        end = 0
        position = content.find(keyword)
        while position != -1:
            line_start = content.rfind("\n", 0, position) + 1
            match = None
            if line_start >= end and (line_start == position or content[line_start:position].isspace()):
                match = prog.match(content, line_start)
            if match is not None:
                yield match
                end = match.end()
            position = content.find(keyword, end if match is not None else position + len(keyword))

    def _scan_functions(self, content: str, file_path: Path, doc_comments: dict, source: Optional[str] = None):
        """Scan for function definitions in masked ``content``.

        ``source`` is the unmasked text, used to read default-value literals.
        """
        source = content if source is None else source
        line_of = _LineNumbers(content)
        for match in self._line_starts_with("function", "function", content):
            name = match.group(1)
            open_index = content.find("(", match.end(1))
            close_index = self._balanced_close(content, open_index) if open_index != -1 else -1
            if close_index == -1:
                continue
            is_constructor = _CONSTRUCTOR.match(content, close_index + 1) is not None

            # Parse parameters on top-level commas
            params = self.split_parameters(content[open_index + 1 : close_index], source[open_index + 1 : close_index])

            # Calculate line number
            line_num = line_of(match.start(1))

            # Check for doc comment
            doc = doc_comments.get(line_num - 1) or doc_comments.get(line_num)

            kind = SymbolKind.CONSTRUCTOR if is_constructor else SymbolKind.FUNCTION

            symbol = Symbol(
                name=name,
                kind=kind,
                location=SymbolLocation(
                    file_path=file_path,
                    line=line_num,
                    column=content.rfind("function", 0, match.start(1)) - content.rfind("\n", 0, match.start(1)),
                ),
                doc_comment=doc,
                parameters=params,
            )
            self.symbols.append(symbol)

    def _scan_enums(self, content: str, file_path: Path):
        """Scan for enum definitions and their values."""
        line_of = _LineNumbers(content)
        for match in self._line_starts_with("enum", "enum", content):
            enum_name = match.group(1)
            enum_body = match.group(2)

            line_num = line_of(match.start(1))

            # Add the enum itself
            self.symbols.append(
                Symbol(
                    name=enum_name, kind=SymbolKind.ENUM, location=SymbolLocation(file_path=file_path, line=line_num)
                )
            )

            # Parse enum values on top-level commas: VALUE, VALUE = 0, VALUE = max(1, 2)
            body_offset = match.start(2)
            offset = 0
            for item in self.split_parameters(enum_body):
                item_index = enum_body.find(item, offset)
                offset = item_index + len(item)
                name_match = re.match(r"([A-Za-z_]\w*)", item)
                if name_match:
                    value_name = name_match.group(1)
                    value_line = line_of(body_offset + item_index)
                    self.symbols.append(
                        Symbol(
                            name=value_name,
                            kind=SymbolKind.ENUM_VALUE,
                            location=SymbolLocation(file_path=file_path, line=value_line),
                            parent_enum=enum_name,
                        )
                    )

    def _scan_macros(self, content: str, file_path: Path):
        """Scan for macro definitions."""
        line_of = _LineNumbers(content)
        for match in self._line_starts_with("macro", "#macro", content):
            name = match.group(1)
            line_num = line_of(match.start(1))

            self.symbols.append(
                Symbol(name=name, kind=SymbolKind.MACRO, location=SymbolLocation(file_path=file_path, line=line_num))
            )

    def _scan_globalvars(self, content: str, file_path: Path):
        """Scan for globalvar declarations."""
        line_of = _LineNumbers(content)
        for match in self._line_starts_with("globalvar", "globalvar", content):
            name = match.group(1)
            line_num = line_of(match.start(1))

            self.symbols.append(
                Symbol(
                    name=name, kind=SymbolKind.GLOBALVAR, location=SymbolLocation(file_path=file_path, line=line_num)
                )
            )

    def reference_counts(self, masked: str) -> Dict[str, int]:
        """How often masked GML uses each word that could name a symbol.

        Call it after the definitions were scanned: a short name counts only if this file defines it.
        A short lowercase name is most likely a local variable; this is a heuristic, not perfect.
        """
        defined_here = {s.name for s in self.symbols}
        if masked.isascii():
            words = masked.encode("ascii").translate(_WORDS_ONLY).decode("ascii").split()
        else:
            words = _WORDS.findall(masked)
        return {
            word: uses
            for word, uses in Counter(words).items()
            if len(word) >= 2
            and word[0] in _WORD_START
            and word not in self.BUILTINS
            and not (len(word) < 4 and word[0].islower() and word not in defined_here)
        }

    @staticmethod
    def places_of(word: str, masked: str) -> List[Tuple[int, int]]:
        """The (line, column) of each use of one word in masked GML."""
        places: List[Tuple[int, int]] = []
        line_of = _LineNumbers(masked)
        for match in re.finditer(rf"\b{re.escape(word)}\b", masked):
            line = line_of(match.start())
            places.append((line, match.start() - line_of.line_start))
        return places

    def _scan_references(self, content: str, file_path: Path, lines: List[str]):
        """Scan masked ``content`` for potential symbol references (context from ``lines``)."""
        uses = sorted(
            (line, column, word)
            for word in self.reference_counts(content)
            for line, column in self.places_of(word, content)
        )
        self.references.extend(
            SymbolReference(
                symbol_name=word,
                location=SymbolLocation(file_path=file_path, line=line, column=column),
                context=lines[line - 1].strip()[:100],  # First 100 chars for context
            )
            for line, column, word in uses
        )
