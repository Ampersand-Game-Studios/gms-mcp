"""Optional reversible project edits."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .. import changes
from ..mcp_types import Context


def register(mcp: Any, ContextType: Any) -> None:
    from ..register_all import enabled_toolsets

    globals()["Context"] = ContextType
    enabled = enabled_toolsets()

    @mcp.tool()
    async def gm_change_tools(query: str = "", ctx: Context | None = None) -> dict[str, Any]:
        """Find enabled reversible tools by name. Pass an exact name for its step arguments."""
        query = query.strip().lower()
        tools = []
        for spec in await mcp.list_tools():
            if spec.name in changes.EDIT_TOOLS and query in spec.name:
                item: dict[str, Any] = {"tool": spec.name, "toolset": changes.EDIT_TOOLS[spec.name]}
                if query == spec.name:
                    schema = spec.input_schema
                    item["arguments"] = {
                        k: v
                        for k, v in schema["properties"].items()
                        if k not in {"project_root", "prefer_cli", "dry_run"}
                    }
                    item["required"] = schema.get("required", [])
                tools.append(item)
        return {"ok": True, "tools": tools}

    @mcp.tool()
    async def gm_change_preview(
        steps: list[dict[str, Any]], preview_room: str = "", project_root: str = ".", ctx: Context | None = None
    ) -> dict[str, Any]:
        """Preview 1-32 ordered edits on a copy. Each step has tool and arguments. Omit project_root, prefer_cli and dry_run inside steps. Set preview_room to a room name to inspect the staged PNG with cameras, origins and sprite bounds (requires rooms). Inspect files before applying the change_id."""
        from .visual import run_visual
        from ..results import attach_result_image

        images: list[bytes] = []
        result = await asyncio.to_thread(
            run_visual, changes.preview, Path(project_root), steps, enabled, preview_room, images
        )
        if result.get("ok") and images:
            attach_result_image(images[0])
        return result

    @mcp.tool()
    def gm_change_history(project_root: str = ".", ctx: Context | None = None) -> dict[str, Any]:
        """List recent applied or undone batches for this project, newest first, without file contents."""
        return changes.history(Path(project_root))

    def transition(root: str, key: str, action: str) -> dict[str, Any]:
        try:
            return changes.restore(Path(root), key, action, enabled)
        except ValueError as error:
            return {"ok": False, "error": str(error)}

    @mcp.tool()
    def gm_change_apply(change_id: str, project_root: str = ".", ctx: Context | None = None) -> dict[str, Any]:
        """Apply a reviewed preview as one transaction. Refuses changed files."""
        return transition(project_root, change_id, "apply")

    @mcp.tool()
    def gm_change_undo(change_id: str, project_root: str = ".", ctx: Context | None = None) -> dict[str, Any]:
        """Undo one applied change if its files still match the applied versions."""
        return transition(project_root, change_id, "undo")

    @mcp.tool()
    def gm_change_redo(change_id: str, project_root: str = ".", ctx: Context | None = None) -> dict[str, Any]:
        """Reapply an undone change if its files still match the restored versions."""
        return transition(project_root, change_id, "redo")
