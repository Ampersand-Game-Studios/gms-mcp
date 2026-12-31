"""Function-level GML tools. Mutations run under the server transaction."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Literal

from gms_helpers.exceptions import ValidationError
from gms_helpers.gml_index.intelligence import Project

from ..mcp_types import Context


def _run(root: str, operation: Callable[[Project], dict[str, Any]]) -> dict[str, Any]:
    try:
        return operation(Project(Path(root)))
    except (ValidationError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


def register(mcp: Any, ContextType: Any) -> None:
    globals()["Context"] = ContextType

    @mcp.tool()
    def gm_gml_read_function(
        function_name: str,
        file_path: str = "",
        line: int | None = None,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read one GML function including its signature, exact code, range and SHA-256. Use a relative file_path and 1-based declaration line to disambiguate."""
        return _run(project_root, lambda p: p.read(function_name, file_path, line))

    @mcp.tool()
    def gm_gml_call_graph(
        symbol_name: str,
        direction: Literal["callers", "callees", "both"] = "both",
        depth: int = 1,
        offset: int = 0,
        limit: int = 100,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Trace direct calls up to 8 hops from a function name or an event file path. Dynamic dispatch and member calls are excluded. Each edge gives the call site and resolution."""
        return _run(project_root, lambda p: p.graph(symbol_name, direction, depth, offset, limit))

    @mcp.tool()
    def gm_gml_analyze(
        file_path: str = "", offset: int = 0, limit: int = 100, project_root: str = ".", ctx: Context | None = None
    ) -> dict[str, Any]:
        """Find possible unused functions, unresolved calls, duplicates, enum, argument and delimiter problems. Filter by relative file_path. These static hints need compile or runtime confirmation."""
        return _run(project_root, lambda p: p.analyze(file_path, offset, limit))

    @mcp.tool()
    def gm_gml_edit_function(
        action: Literal["insert", "replace", "remove"],
        function_name: str,
        file_path: str = "",
        code: str = "",
        line: int | None = None,
        expected_sha256: str = "",
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Preview by default. Insert appends to an existing .gml file. Insert and replace take one complete named function. For replace or remove pass expected_sha256 from gm_gml_read_function. Use gm_change_preview for reversible batches."""
        return _run(
            project_root, lambda p: p.edit(action, function_name, file_path, line, code, expected_sha256, dry_run)
        )

    @mcp.tool()
    def gm_gml_rename_symbol(
        symbol_name: str, new_name: str, dry_run: bool = True, project_root: str = ".", ctx: Context | None = None
    ) -> dict[str, Any]:
        """Preview a project-wide rename of a script function, constructor, enum, Enum.Member, macro or globalvar. Pass only the new identifier. Leaves asset names, comments, strings and unrelated members alone. Use gm_change_preview and gm_change_apply for a reviewed edit."""
        return _run(project_root, lambda p: p.rename(symbol_name, new_name, dry_run))
