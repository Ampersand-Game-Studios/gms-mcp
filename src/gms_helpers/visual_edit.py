"""Small, validated edits to the existing GameMaker resources, preserving unknown fields."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image

from .path_safety import project_child_path, validate_resource_name
from .project_validation import resolve_asset_reference
from .room_instance_helper import require_current_room_format
from .utils import load_json_loose, save_json_loose

Data = dict[str, Any]
ORIGINS = (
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
)


def resource(root: Path, name: str, kind: str) -> tuple[Path, Data]:
    ref = resolve_asset_reference(root, name, kind)
    path = project_child_path(ref["path"], project_root=root)
    data = load_json_loose(path)
    if not data or data.get("resourceType") != kind:
        raise ValueError(f"Invalid {kind} resource {name}.")
    return path, data


def sprite_size(sprite: Data) -> tuple[int, int]:
    width, height = sprite["width"], sprite["height"]
    if type(width) is not int or type(height) is not int or min(width, height) < 1 or width * height > 16_777_216:
        raise ValueError("Invalid sprite dimensions or sprite exceeds 16 megapixels.")
    return width, height


def frame_path(path: Path, frame: Data) -> Path:
    name = validate_resource_name(frame["name"], "frame")
    target = path.parent / (name + ".png")
    if target.is_symlink() or target.resolve() != target:
        raise ValueError("Linked frame images are unsupported.")
    return target


def read_frame(path: Path, sprite: Data, index: int) -> Image.Image:
    frames = sprite["frames"]
    if not frames:
        raise ValueError("Sprite has no frames.")
    target = frame_path(path, frames[index % len(frames)])
    try:
        png = Image.open(target, formats=["PNG"])
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Cannot read PNG for {path.stem} frame {index}.") from exc
    with png as image:
        if image.size != sprite_size(sprite):
            raise ValueError(f"Frame size differs from {path.stem}.")
        return image.convert("RGBA")


def _sprite(root: Path, name: str) -> tuple[Path, Data, int, int]:
    path, data = resource(root, name, "GMSprite")
    if "$GMSprite" not in data or data.get("resourceVersion") != "2.0" or data.get("type", 0) != 0:
        raise ValueError("Use a current bitmap sprite.")
    return path, data, *sprite_size(data)


def _finish(path: Path, data: Data, before: Data, after: Data, dry_run: bool) -> Data:
    if before != after and not dry_run:
        save_json_loose(path, data)
    return {"ok": True, "dry_run": dry_run, "asset": path.stem, "before": before, "after": after}


def set_origin(root: Path, name: str, preset: str, x: int | None, y: int | None, dry_run: bool) -> Data:
    path, data, w, h = _sprite(root, name)
    origin = ORIGINS.index(preset)
    if preset == "custom":
        if x is None or y is None or max(abs(x), abs(y)) > 2**31 - 1:
            raise ValueError("Custom origins require signed 32-bit x and y.")
    else:
        if x is not None or y is not None:
            raise ValueError("Use custom to set origin coordinates.")
        x = (0, w // 2, w)[origin % 3]
        y = (0, h // 2, h)[origin // 3]
    seq = data["sequence"]
    before = {"origin": data["origin"], "x": seq["xorigin"], "y": seq["yorigin"]}
    data["origin"] = origin
    seq.update(xorigin=x, yorigin=y)
    return _finish(path, data, before, {"origin": origin, "x": x, "y": y}, dry_run)


def _alpha_bounds(path: Path, sprite: Data, tolerance: int) -> tuple[int, int, int, int]:
    w, h = sprite_size(sprite)
    left, top, right, bottom = w, h, 0, 0
    if w * h * len(sprite["frames"]) > 134_217_728:
        raise ValueError("Combined sprite frames exceed the mask scan limit.")
    for i in range(len(sprite["frames"])):
        alpha = read_frame(path, sprite, i).getchannel("A")
        box = alpha.point([255 if a > tolerance else 0 for a in range(256)]).getbbox()
        if box:
            left, top, right, bottom = min(left, box[0]), min(top, box[1]), max(right, box[2]), max(bottom, box[3])
    if right <= left or bottom <= top:
        raise ValueError("No pixels exceed the alpha tolerance.")
    return left, top, right - 1, bottom - 1


def set_mask(
    root: Path, name: str, mode: str, bounds: tuple[int, int, int, int] | None, tolerance: int | None, dry_run: bool
) -> Data:
    path, data, w, h = _sprite(root, name)
    if (mode == "manual") != (bounds is not None):
        raise ValueError("Only manual mode takes bounds [left, top, right, bottom].")
    threshold = data.get("collisionTolerance", 0) if tolerance is None else tolerance
    if not 0 <= threshold <= 255:
        raise ValueError("Use alpha tolerance 0–255.")
    if mode == "automatic":
        bounds = _alpha_bounds(path, data, threshold)
    elif mode == "full":
        bounds = (0, 0, w - 1, h - 1)
    if bounds is None:
        raise ValueError("Missing bounds.")
    left, top, right, bottom = bounds
    if not (0 <= left <= right < w and 0 <= top <= bottom < h):
        raise ValueError("Inclusive bounds must be ordered and inside the sprite.")
    after = {
        "bboxMode": ("automatic", "full", "manual").index(mode),
        "collisionTolerance": threshold,
        "bbox_left": left,
        "bbox_top": top,
        "bbox_right": right,
        "bbox_bottom": bottom,
    }
    before = {key: data.get(key) for key in after}
    data.update(after)
    return _finish(path, data, before, after, dry_run)


def set_camera(
    root: Path,
    name: str,
    index: int,
    enabled: bool | None,
    visible: bool | None,
    camera: tuple[int, int, int, int] | None,
    viewport: tuple[int, int, int, int] | None,
    follow: str | None,
    border: tuple[int, int] | None,
    speed: tuple[int, int] | None,
    dry_run: bool,
) -> Data:
    path, room = resource(root, name, "GMRoom")
    require_current_room_format(room, name)
    views, settings = room["views"], room["viewSettings"]
    if len(views) != 8 or not 0 <= index < 8:
        raise ValueError("Expected eight views and a view index from 0 to 7.")
    view = views[index]
    if view.get("inherit") or settings.get("inheritViewSettings"):
        raise ValueError("Edit inherited cameras in the parent room.")
    if all(v is None for v in (enabled, visible, camera, viewport, follow, border, speed)):
        raise ValueError("Provide at least one camera setting.")

    def describe():
        return {"index": index, "enableViews": settings["enableViews"], "view": dict(view)}

    before = describe()
    if enabled is not None:
        settings["enableViews"] = enabled
    if visible is not None:
        view["visible"] = visible
    if follow is not None:
        view["objectId"] = resolve_asset_reference(root, follow, "GMObject") if follow else None
    for suffix, values in (("view", camera), ("port", viewport)):
        if values is not None:
            if min(values[2:]) <= 0 or max(map(abs, values)) > 2**31 - 1:
                raise ValueError("Use 32-bit coordinates and positive dimensions.")
            view.update({k + suffix: v for k, v in zip("xywh", values)})
    for key, pair, minimum in (("border", border, 0), ("speed", speed, -1)):
        if pair is not None:
            if min(pair) < minimum or max(pair) > 2**31 - 1:
                raise ValueError(f"Invalid follow {key}.")
            view["h" + key], view["v" + key] = pair
    return _finish(path, room, before, describe(), dry_run)
