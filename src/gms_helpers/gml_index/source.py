"""Offset-preserving GML source model for function edits and direct call analysis."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any

from .scanner import GMLScanner

IDENTIFIER = re.compile(r"[a-zA-Z_]\w*", re.ASCII)
# Use a single pass so delimiters in comments and literals never change a span.
_LEX = re.compile(
    r"""(?P<skip>\s+|//[^\r\n]*|/\*.*?\*/|\#(?:end)?region\b[^\r\n]*)
    |(?P<string>@"[^"]*"|@'[^']*'|\$?"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
    |(?P<bad>/\*|["'])
    |\#macro\b|\w+|==|!=|<=|>=|:=|\+\+|--|.""",
    re.VERBOSE | re.DOTALL,
)
PAIRS = {"(": ")", "[": "]", "{": "}"}


@dataclass(eq=False)
class Function:
    name: str
    start: int
    end: int
    parameters: list[str]
    constructor: bool
    named: bool
    locals: set[str] = field(default_factory=set)
    parent: Function | None = None

    def shadows(self, name: str) -> bool:
        scope: Function | None = self
        while scope:
            if name in scope.locals:
                return True
            scope = scope.parent
        return False


class Source:
    def __init__(self, path: str, text: str):
        self.path = path
        self.text = text
        self.lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", text))]
        self.words: list[str] = []
        self.offsets: list[int] = []
        self.close: dict[int, int] = {}
        self.issues: list[dict[str, Any]] = []
        self.templates: list[str] = []
        self.functions: dict[int, Function] = {}
        self.declarations: dict[int, tuple[str, str]] = {}
        self.enum_values: dict[int, str] = {}
        self.scope: list[Function] = []
        self.root = Function("", 0, len(text), [], False, False)
        self._lex()
        self._parse()

    def word(self, i: int) -> str:
        return self.words[i] if 0 <= i < len(self.words) else ""

    def at(self, i: int) -> dict[str, Any]:
        offset = self.offsets[i]
        line = bisect_right(self.lines, offset)
        return {"file": self.path, "line": line, "column": offset - self.lines[line - 1] + 1}

    def _lex(self) -> None:
        stack = []
        for token in _LEX.finditer(self.text):
            if token.lastgroup == "skip":
                continue
            i = len(self.words)
            value = token.group()
            self.offsets.append(token.start())
            if token.lastgroup == "string":
                if value.startswith('$"') and "{" in value:
                    self.templates.append(value)
                value = '""'
            self.words.append(value)
            if token.lastgroup == "bad":
                self.issues.append({**self.at(i), "kind": "unterminated_literal_or_comment"})
                break
            if value in PAIRS:
                stack.append(i)
            elif value in PAIRS.values():
                if stack and PAIRS[self.words[stack[-1]]] == value:
                    self.close[stack.pop()] = i
                else:
                    self.issues.append({**self.at(i), "kind": "unexpected_closer", "symbol": value})
        for i in stack:
            self.issues.append({**self.at(i), "kind": "missing_closer", "symbol": PAIRS[self.words[i]]})

    def parts(self, opening: int):
        """Half-open token ranges separated by top-level commas."""
        stop = self.close[opening]
        start = i = opening + 1
        while i < stop:
            if self.words[i] == ",":
                yield start, i
                start = i + 1
            i = self.close.get(i, i) + 1
        if start < stop:
            yield start, stop

    def _function(self, i: int) -> Function | None:
        named = bool(IDENTIFIER.fullmatch(self.word(i + 1)))
        name = self.word(i + 1) if named else ""
        opening = i + 1 + int(named)
        if self.word(opening) != "(" or opening not in self.close:
            return None
        j = self.close[opening] + 1
        if (
            self.word(j) == ":"
            and IDENTIFIER.fullmatch(self.word(j + 1))
            and self.word(j + 2) == "("
            and j + 2 in self.close
        ):
            j = self.close[j + 2] + 1
        constructor = self.word(j) == "constructor"
        j += int(constructor)
        if self.word(j) != "{" or j not in self.close:
            return None
        if not named and self.word(i - 1) in ("=", ":", ":=") and IDENTIFIER.fullmatch(self.word(i - 2)):
            name = self.word(i - 2)
        args = self.text[self.offsets[opening] + 1 : self.offsets[self.close[opening]]]
        parameters = GMLScanner.split_parameters(GMLScanner.mask_comments_and_strings(args), args)
        fn = Function(name, i, self.close[j], parameters, constructor, named)
        for first, last in self.parts(opening):
            if first == last or not IDENTIFIER.fullmatch(self.word(first)):
                self.issues.append({**self.at(opening), "kind": "invalid_parameter"})
            else:
                fn.locals.add(self.word(first))
        return fn

    def _parse(self) -> None:
        current = self.root
        for i, word in enumerate(self.words):
            if word == "function":
                fn = self._function(i)
                if fn is None:
                    self.issues.append({**self.at(i), "kind": "invalid_function"})
                else:
                    fn.parent = current
                    if fn.named:
                        self.declarations[i + 1] = (fn.name, "constructor" if fn.constructor else "function")
                        if current is not self.root:
                            current.locals.add(fn.name)
                    self.functions[i] = fn
                    current = fn
            self.scope.append(current)
            if word in ("var", "static", "globalvar"):
                j = i + 1
                while IDENTIFIER.fullmatch(self.word(j)):
                    if word == "globalvar":
                        self.declarations[j] = (self.word(j), "globalvar")
                    else:
                        current.locals.add(self.word(j))
                    j += 1
                    if self.word(j) in ("=", ":="):
                        j += 1
                        while j < len(self.words) and self.words[j] not in (",", ";", "}", ")"):
                            if self.words[j] in ("var", "return", "static", "function") and j > i + 3:
                                break
                            j = self.close.get(j, j) + 1
                    if self.word(j) != ",":
                        break
                    j += 1
            elif word == "catch" and self.word(i + 1) == "(":
                current.locals.add(self.word(i + 2))
            elif word == "#macro":
                pos = i + 3 if self.word(i + 2) == ":" else i + 1
                if IDENTIFIER.fullmatch(self.word(pos)):
                    self.declarations[pos] = (self.word(pos), "macro")
            elif word == "enum" and self.word(i + 2) == "{" and i + 2 in self.close:
                name = self.word(i + 1)
                self.declarations[i + 1] = (name, "enum")
                parts = list(self.parts(i + 2))
                members = {self.word(first) for first, last in parts if first < last}
                for token in range(i + 3, self.close[i + 2]):
                    if self.words[token] in members and not self.is_member(token):
                        self.enum_values[token] = name + "." + self.words[token]
                for first, last in parts:
                    if first < last:
                        self.declarations[first] = (name + "." + self.word(first), "enum_value")
            while current.parent and current.end == i:
                current = current.parent

    def span(self, fn: Function) -> tuple[int, int]:
        return self.offsets[fn.start], self.offsets[fn.end] + 1

    def is_member(self, i: int) -> bool:
        return self.word(i - 1) == "." or (self.word(i + 1) == ":" and self.word(i - 1) in ("{", ","))

    def global_use(self, i: int) -> bool:
        if i in self.declarations or i in self.enum_values:
            return False
        return not self.is_member(i) and not self.scope[i].shadows(self.words[i])

    def calls(self):
        for i, name in enumerate(self.words):
            if self.word(i + 1) == "(" and i + 1 in self.close and IDENTIFIER.fullmatch(name) and self.global_use(i):
                yield i, name

    def check(self) -> None:
        if self.issues:
            issue = self.issues[0]
            raise ValueError(f"{self.path}:{issue['line']}: {issue['kind']}. Resolve before editing.")
