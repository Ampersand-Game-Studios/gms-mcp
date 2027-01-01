"""Render saved room layout without running project code or writing files."""

from __future__ import annotations

import io
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from .tilemap_codec import layer_tile_dimensions, layer_tile_stream, tile_index, tile_flags
from .visual_edit import Data, resource, read_frame, sprite_size, frame_path


def _rgba(colour: int) -> tuple[int, int, int, int]:
    return colour & 255, (colour >> 8) & 255, (colour >> 16) & 255, (colour >> 24) & 255


def _visible(layers: list[Data]):
    for layer in layers:
        if layer.get("visible", True):
            yield layer
            yield from _visible(layer.get("layers", []))


def _encode(canvas: Image.Image, limit: int) -> tuple[bytes, tuple[int, int]]:
    while True:
        with io.BytesIO() as stream:
            canvas.save(stream, format="PNG")
            if stream.tell() <= limit:
                return stream.getvalue(), canvas.size
        if canvas.size == (1, 1):
            raise ValueError("PNG cannot fit the response budget.")
        canvas = canvas.resize(
            (max(1, canvas.width * 3 // 4), max(1, canvas.height * 3 // 4)), Image.Resampling.LANCZOS
        )


class Renderer:
    def __init__(self, root: Path, name: str, max_size: int, show_masks: bool):
        if not 64 <= max_size <= 2048:
            raise ValueError("Use max_size from 64 to 2048.")
        self.root = root
        self.show_masks = show_masks
        self.assets: dict[tuple[str, str], tuple[Path, Data]] = {}
        self.images: dict[tuple[Path, int], Image.Image] = {}
        self.inputs: set[Path] = set()
        self.warnings: set[str] = set()
        self.pixels = 0
        self.draw_pixels = 0
        self.draws = 0
        self.instances = 0
        self.tiles = 0
        _, self.room = self.load(name, "GMRoom")
        settings = self.room["roomSettings"]
        self.width, self.height = settings["Width"], settings["Height"]
        if min(self.width, self.height) < 1 or max(self.width, self.height) > 2**31 - 1:
            raise ValueError("Invalid room size.")
        self.zoom = min(1, max_size / max(self.width, self.height))
        self.canvas = Image.new("RGBA", (math.ceil(self.width * self.zoom), math.ceil(self.height * self.zoom)))
        self.draw = ImageDraw.Draw(self.canvas)

    def load(self, name: str, kind: str) -> tuple[Path, Data]:
        key = (name, kind)
        if key not in self.assets:
            path, data = resource(self.root, name, kind)
            self.inputs.add(path)
            self.assets[key] = (path, data)
        return self.assets[key]

    def frame(self, ref: Data, index: int = 0) -> tuple[Data, Image.Image]:
        path, sprite = self.load(ref["name"], "GMSprite")
        if not sprite["frames"]:
            raise ValueError(f"No frames in {path.stem}.")
        index %= len(sprite["frames"])
        key = (path, index)
        if key not in self.images:
            w, h = sprite_size(sprite)
            self.pixels += w * h
            if self.pixels > 48_000_000:
                raise ValueError("Room artwork exceeds the 48 megapixel preview budget.")
            self.images[key] = read_frame(path, sprite, index)
            self.inputs.add(frame_path(path, sprite["frames"][index]))
        return sprite, self.images[key]

    def blit(
        self,
        image: Image.Image,
        x: float,
        y: float,
        sx: float = 1,
        sy: float = 1,
        rotation: float = 0,
        ox: float = 0,
        oy: float = 0,
        colour: int = 0xFFFFFFFF,
        mask: Data | None = None,
    ):
        """Inverse-map just the visible rectangle. Never allocate an instance-sized intermediate."""
        if not sx or not sy:
            return
        c, s = math.cos(math.radians(rotation)), math.sin(math.radians(rotation))
        z = self.zoom

        def corner(u, v):
            dx, dy = (u - ox) * sx, (v - oy) * sy
            return (x + c * dx + s * dy) * z, (y - s * dx + c * dy) * z

        def corners(l, t, r, b):
            return [corner(l, t), corner(r, t), corner(r, b), corner(l, b)]

        xs, ys = zip(*corners(0, 0, *image.size))
        left, top = max(0, math.floor(min(xs))), max(0, math.floor(min(ys)))
        right, bottom = min(self.canvas.width, math.ceil(max(xs))), min(self.canvas.height, math.ceil(max(ys)))
        if right <= left or bottom <= top:
            return
        self.draws += 1
        self.draw_pixels += (right - left) * (bottom - top)
        if self.draws > 250_000 or self.draw_pixels > 96_000_000:
            raise ValueError("Room exceeds the preview drawing budget.")
        dx, dy = left / z - x, top / z - y
        matrix = (
            c / (z * sx),
            -s / (z * sx),
            ox + (c * dx - s * dy) / sx,
            s / (z * sy),
            c / (z * sy),
            oy + (s * dx + c * dy) / sy,
        )
        part = image.transform((right - left, bottom - top), Image.Transform.AFFINE, matrix)
        if colour != 0xFFFFFFFF:
            part = ImageChops.multiply(part, Image.new("RGBA", part.size, _rgba(colour)))
        self.canvas.alpha_composite(part, (left, top))
        if mask and self.show_masks:
            box = corners(mask["bbox_left"], mask["bbox_top"], mask["bbox_right"] + 1, mask["bbox_bottom"] + 1)
            # Outline the overlay so it remains visible on light and similarly coloured sprites.
            self.draw.line(box + [box[0]], fill="#131828", width=4, joint="curve")
            self.draw.line(box + [box[0]], fill="#ffcc42", width=2, joint="curve")
            self.draw.ellipse((x * z - 3, y * z - 3, x * z + 3, y * z + 3), fill="#ff5185", outline="#131828")

    def instance(self, inst: Data):
        if inst.get("ignore"):
            return
        x, y = inst["x"], inst["y"]
        ref = inst.get("spriteId")
        if inst.get("objectId"):
            _, obj = self.load(inst["objectId"]["name"], "GMObject")
            if not obj.get("visible", True):
                return
            ref = obj.get("spriteId")
        self.instances += 1
        if not ref:
            self.warnings.add("Placements without sprites are marked with pink crosses.")
            for sign in (-1, 1):
                self.draw.line(
                    (x * self.zoom - 3, y * self.zoom - sign * 3, x * self.zoom + 3, y * self.zoom + sign * 3),
                    fill="#ff5185",
                )
            return
        sprite, image = self.frame(ref, int(inst.get("imageIndex", 0)))
        seq = sprite["sequence"]
        self.blit(
            image,
            x,
            y,
            inst.get("scaleX", 1),
            inst.get("scaleY", 1),
            inst.get("rotation", 0),
            seq["xorigin"],
            seq["yorigin"],
            inst.get("colour", 0xFFFFFFFF),
            sprite,
        )

    def background(self, layer: Data):
        colour = layer.get("colour", 0xFFFFFFFF)
        if not layer.get("spriteId"):
            self.canvas.alpha_composite(Image.new("RGBA", self.canvas.size, _rgba(colour)))
            return
        _, image = self.frame(layer["spriteId"])
        x, y = layer.get("x", 0), layer.get("y", 0)
        if layer.get("stretch"):
            self.blit(image, x, y, self.width / image.width, self.height / image.height, colour=colour)
            return

        def positions(start, step, stop, tiled):
            if not tiled:
                return [start]
            start = start % step
            if start:
                start -= step
            return range(int(start), stop, step)

        xs = positions(x, image.width, self.width, layer.get("htiled"))
        ys = positions(y, image.height, self.height, layer.get("vtiled"))
        if len(xs) * len(ys) > 250_000:
            raise ValueError("Too many repeated background sprites.")
        for xx in xs:
            for yy in ys:
                self.blit(image, xx, yy, colour=colour)

    def tilemap(self, layer: Data):
        cols, _ = layer_tile_dimensions(layer["tiles"])
        cells, _ = layer_tile_stream(layer["tiles"])
        if not layer.get("tilesetId") and not any(map(tile_index, cells)):
            return
        _, ts = self.load(layer["tilesetId"]["name"], "GMTileSet")
        _, atlas = self.frame(ts["spriteId"])
        w, h = ts["tileWidth"], ts["tileHeight"]
        xoff, yoff = ts.get("tilexoff", 0), ts.get("tileyoff", 0)
        gap_x, gap_y = ts.get("tilehsep", 0), ts.get("tilevsep", 0)
        if min(w, h) <= 0 or min(xoff, yoff, gap_x, gap_y) < 0:
            raise ValueError("Invalid tileset dimensions.")
        across = (atlas.width - xoff + gap_x) // (w + gap_x)
        if across < 1:
            raise ValueError("Tile width exceeds sprite.")
        for i, raw in enumerate(cells):
            index = tile_index(raw)
            if not index:
                continue
            u = xoff + (index % across) * (w + gap_x)
            v = yoff + (index // across) * (h + gap_y)
            if v + h > atlas.height:
                raise ValueError("Tile index outside tileset sprite.")
            x, y = layer.get("x", 0) + i % cols * w, layer.get("y", 0) + i // cols * h
            if x + w <= 0 or y + h <= 0 or x >= self.width or y >= self.height:
                continue
            self.draw_pixels += w * h
            if self.draw_pixels > 96_000_000:
                raise ValueError("Tilemap exceeds the preview drawing budget.")
            tile = atlas.crop((u, v, u + w, v + h))
            flags = tile_flags(raw)
            if flags["mirror"]:
                tile = tile.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            if flags["flip"]:
                tile = tile.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
            if flags["rotate"]:
                tile = tile.transpose(Image.Transpose.ROTATE_90)
            self.blit(
                tile,
                x,
                y,
                w / tile.width,
                h / tile.height,
            )
            self.tiles += 1

    def render(self, show_cameras: bool, limit: int) -> tuple[Data, bytes]:
        if self.room.get("parentRoom"):
            self.warnings.add("Parent room content is not expanded.")
        for layer in sorted(_visible(self.room["layers"]), key=lambda l: l.get("depth", 0), reverse=True):
            kind = layer["resourceType"]
            if kind == "GMRBackgroundLayer":
                self.background(layer)
            elif kind == "GMRTileLayer":
                self.tilemap(layer)
            elif kind == "GMRInstanceLayer":
                for inst in layer["instances"]:
                    self.instance(inst)
            elif kind == "GMRAssetLayer":
                for item in layer["assets"]:
                    if item.get("spriteId"):
                        self.instance(item)
                    else:
                        self.warnings.add("Non-sprite assets are omitted.")
            elif kind != "GMRLayer" and not layer.get("layers"):
                self.warnings.add(f"Unsupported layer type {kind} omitted.")
        cameras = []
        if self.room.get("viewSettings", {}).get("enableViews"):
            for i, view in enumerate(self.room["views"]):
                if not view.get("visible"):
                    continue
                x, y, w, h = [view[key + "view"] for key in "xywh"]
                cameras.append(
                    {
                        "index": i,
                        "camera": [x, y, w, h],
                        "viewport": [view[key + "port"] for key in "xywh"],
                        "follow": (view.get("objectId") or {}).get("name"),
                    }
                )
                if show_cameras:
                    self.draw.rectangle(
                        tuple(round(n * self.zoom) for n in (x, y, x + w - 1, y + h - 1)), outline="#37e4ff", width=2
                    )
        image, (width, height) = _encode(self.canvas, limit)
        return {
            "ok": True,
            "room": self.room["name"],
            "width": width,
            "height": height,
            "room_width": self.width,
            "room_height": self.height,
            "instances": self.instances,
            "tiles": self.tiles,
            "cameras": cameras,
            "warnings": sorted(self.warnings),
        }, image
