"""GML file scanner for extracting symbols and references."""

import re
from pathlib import Path
from typing import Dict, List, Tuple, Optional

from .symbols import Symbol, SymbolKind, SymbolLocation, SymbolReference


# Everything whose text is not code. Each branch starts with a plain character, which lets the
# regex engine skip ordinary code at full speed.
_NOT_CODE = re.compile(
    r"""//[^\n]*
    |/\*(?:.*?\*/|.*)
    |\#(?:end)?region[^\n]*
    |@"([^"]*)
    |@'([^']*)
    |"([^"\\\n]*(?:\\.?[^"\\\n]*)*)"?
    |'([^'\\\n]*(?:\\.?[^'\\\n]*)*)'?""",
    re.VERBOSE | re.DOTALL,
)
_NOT_NEWLINE = re.compile(r"[^\n]")
_CONSTRUCTOR = re.compile(r"\s*(?::\s*\w+\s*\([^)]*\)\s*)?constructor\b")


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

    # Pattern for identifying word tokens (potential references)
    WORD_PATTERN = re.compile(r"\b([a-zA-Z_]\w*)\b")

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
        copied = 0
        position = 0
        while (match := _NOT_CODE.search(content, position)) is not None:
            position = match.end()
            # The text of a string is the group that matched; a comment or label is blanked whole.
            start, end = match.span(match.lastindex or 0)
            if content[start : start + 1] == "#" and match.lastindex is None:
                # A region's label is free text, like a comment: its words are not references.
                if content[content.rfind("\n", 0, start) + 1 : start].strip():
                    position = start + 1
                    continue
            elif match.lastindex is not None and content[match.start()] == "@":
                position = end + 1  # Past the closing quote.
            text = content[start:end]
            masked.append(content[copied:start])
            masked.append(" " * len(text) if "\n" not in text else _NOT_NEWLINE.sub(" ", text))
            copied = end
        masked.append(content[copied:])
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
        depth = 0
        start = 0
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

        # Extract doc comments for functions (from the real text)
        doc_comments = self._extract_doc_comments(content.split("\n")) if "/" in content else {}

        # Find function definitions
        self._scan_functions(masked, file_path, doc_comments, content)

        # Find enum definitions
        self._scan_enums(masked, file_path)

        # Find macro definitions
        self._scan_macros(masked, file_path)

        # Find globalvar declarations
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

    def _extract_doc_comments(self, lines: List[str]) -> dict:
        """Extract JSDoc-style comments that precede functions.

        Returns dict mapping line number -> doc comment text
        """
        doc_comments = {}
        current_doc = []
        in_doc = False

        for i, line in enumerate(lines):
            stripped = line.strip()

            if stripped.startswith("///") or stripped.startswith("/**"):
                in_doc = True
                current_doc.append(stripped.lstrip("/*").strip())
            elif in_doc and (stripped.startswith("*") or stripped.startswith("//")):
                current_doc.append(stripped.lstrip("*/").strip())
            elif in_doc:
                if current_doc:
                    # Store doc comment for the next non-empty line
                    doc_comments[i] = "\n".join(current_doc)
                current_doc = []
                in_doc = False

        return doc_comments

    def _scan_functions(self, content: str, file_path: Path, doc_comments: dict, source: Optional[str] = None):
        """Scan for function definitions in masked ``content``.

        ``source`` is the unmasked text, used to read default-value literals.
        """
        source = content if source is None else source
        for match in self.PATTERNS["function"].finditer(content):
            name = match.group(1)
            open_index = content.find("(", match.end(1))
            close_index = self._balanced_close(content, open_index) if open_index != -1 else -1
            if close_index == -1:
                continue
            is_constructor = _CONSTRUCTOR.match(content, close_index + 1) is not None

            # Parse parameters on top-level commas
            params = self.split_parameters(content[open_index + 1 : close_index], source[open_index + 1 : close_index])

            # Calculate line number
            line_num = content.count("\n", 0, match.start(1)) + 1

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
        for match in self.PATTERNS["enum"].finditer(content):
            enum_name = match.group(1)
            enum_body = match.group(2)

            line_num = content.count("\n", 0, match.start(1)) + 1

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
                    value_line = content.count("\n", 0, body_offset + item_index) + 1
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
        for match in self.PATTERNS["macro"].finditer(content):
            name = match.group(1)
            line_num = content.count("\n", 0, match.start(1)) + 1

            self.symbols.append(
                Symbol(name=name, kind=SymbolKind.MACRO, location=SymbolLocation(file_path=file_path, line=line_num))
            )

    def _scan_globalvars(self, content: str, file_path: Path):
        """Scan for globalvar declarations."""
        for match in self.PATTERNS["globalvar"].finditer(content):
            name = match.group(1)
            line_num = content.count("\n", 0, match.start(1)) + 1

            self.symbols.append(
                Symbol(
                    name=name, kind=SymbolKind.GLOBALVAR, location=SymbolLocation(file_path=file_path, line=line_num)
                )
            )

    def reference_places(self, masked: str) -> Dict[str, List[Tuple[int, int]]]:
        """Every word of masked GML that could name a symbol, with the (line, column) of each use.

        Call it after the definitions were scanned: a short name counts only if this file defines it.
        """
        defined_here = {s.name for s in self.symbols}
        places: Dict[str, List[Tuple[int, int]]] = {}
        for line_num, line in enumerate(masked.split("\n"), start=1):
            for match in self.WORD_PATTERN.finditer(line):
                word = match.group()
                if word in places:
                    places[word].append((line_num, match.start()))
                else:
                    places[word] = [(line_num, match.start())]
        # Judged once per name, not once per use. A short lowercase name is most likely a local
        # variable; this is a heuristic, not perfect.
        return {
            word: uses
            for word, uses in places.items()
            if word not in self.BUILTINS
            and len(word) >= 2
            and not (word[0].islower() and len(word) < 4 and word not in defined_here)
        }

    def _scan_references(self, content: str, file_path: Path, lines: List[str]):
        """Scan masked ``content`` for potential symbol references (context from ``lines``)."""
        uses = sorted(
            (line, column, word) for word, places in self.reference_places(content).items() for line, column in places
        )
        self.references.extend(
            SymbolReference(
                symbol_name=word,
                location=SymbolLocation(file_path=file_path, line=line, column=column),
                context=lines[line - 1].strip()[:100],  # First 100 chars for context
            )
            for line, column, word in uses
        )
