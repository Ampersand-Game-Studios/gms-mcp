"""MCP boundaries for room and sprite tools."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Literal

from gms_helpers.exceptions import GMSError
from gms_helpers.room_instance_helper import transform_instance
from gms_helpers.visual_edit import Data, set_camera, set_mask, set_origin

from ..mcp_types import Context
from ..results import MAX_INLINE_IMAGE_BYTES, attach_result_image


def run_visual(operation: Callable[..., Data], *args: Any, **kwargs: Any) -> Data:
    try:
        return operation(*args, **kwargs)
    except (GMSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, KeyError, IndexError, TypeError, OverflowError, AttributeError):
        return {"ok": False, "error": "Check the resource format and referenced frame images."}


def register_rooms(mcp: Any, ContextType: Any) -> None:
    globals()["Context"] = ContextType

    @mcp.tool()
    async def gm_room_preview(
        room_name: str,
        max_size: int = 1280,
        show_cameras: bool = True,
        show_masks: bool = False,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Return a PNG of the saved room, without a build or file writes. Draw backgrounds, tiles and placed sprites, with optional cyan cameras and amber sprite bounds with pink origins. Static only. No game code, effects or animation. max_size limits the longer side (64–2048)."""
        from gms_helpers.room_preview import Renderer

        images = []

        def render():
            info, png = Renderer(Path(project_root), room_name, max_size, show_masks).render(
                show_cameras, MAX_INLINE_IMAGE_BYTES
            )
            images.append(png)
            return info

        result = await asyncio.to_thread(run_visual, render)
        if images:
            attach_result_image(images[0])
        return result

    @mcp.tool()
    def gm_room_instance_modify(
        room_name: str,
        instance_id: str,
        x: float | None = None,
        y: float | None = None,
        scale_x: float | None = None,
        scale_y: float | None = None,
        rotation: float | None = None,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Preview an in-place transform of an instance from gm_room_instance_list. Coordinates are room pixels, rotation is in degrees and negative scales mirror. Omitted fields, ID, order and creation code stay intact."""
        return run_visual(
            transform_instance,
            Path(project_root),
            room_name,
            instance_id,
            dry_run,
            x=x,
            y=y,
            scaleX=scale_x,
            scaleY=scale_y,
            rotation=rotation,
        )

    @mcp.tool()
    def gm_room_camera_set(
        room_name: str,
        index: int = 0,
        enabled: bool | None = None,
        visible: bool | None = None,
        camera: tuple[int, int, int, int] | None = None,
        viewport: tuple[int, int, int, int] | None = None,
        follow: str | None = None,
        border: tuple[int, int] | None = None,
        speed: tuple[int, int] | None = None,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Preview edits to view 0–7. enabled toggles views room-wide, visible activates this slot. camera (room) and viewport (display) take [x,y,width,height]. Follow a registered object or pass an empty string to clear. border and speed take [horizontal,vertical], speed -1 snaps. Omitted fields stay intact."""
        return run_visual(
            set_camera,
            Path(project_root),
            room_name,
            index,
            enabled,
            visible,
            camera,
            viewport,
            follow,
            border,
            speed,
            dry_run,
        )


def register_sprites(mcp: Any, ContextType: Any) -> None:
    globals()["Context"] = ContextType

    @mcp.tool()
    def gm_sprite_origin_set(
        sprite_name: str,
        origin: Literal[
            "top_left",
            "top_center",
            "top_right",
            "middle_left",
            "middle_center",
            "middle_right",
            "bottom_left",
            "bottom_center",
            "bottom_right",
            "custom",
        ],
        x: int | None = None,
        y: int | None = None,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Preview a sprite pivot preset or custom integer x and y in sprite pixels. Updates the origin and sequence together for all uses of the sprite."""
        return run_visual(set_origin, Path(project_root), sprite_name, origin, x, y, dry_run)

    @mcp.tool()
    def gm_sprite_mask_set(
        sprite_name: str,
        mode: Literal["automatic", "full", "manual"],
        bounds: tuple[int, int, int, int] | None = None,
        tolerance: int | None = None,
        dry_run: bool = True,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Preview collision bounds, preserving the mask shape. Automatic uses the union of pixels above alpha tolerance (0–255) across frames. Manual takes inclusive [left,top,right,bottom]. Full covers the sprite."""
        return run_visual(set_mask, Path(project_root), sprite_name, mode, bounds, tolerance, dry_run)
