"""Sprite import utilities for strip/sheet conversion."""

from pathlib import Path
from io import BytesIO
from typing import Literal, Tuple, List, Optional, TYPE_CHECKING

from .utils import atomic_write_bytes, generate_uuid, ensure_directory, load_json_loose, save_pretty_json
from .exceptions import ValidationError
from .path_safety import assert_project_tree_contained, project_relative_path, validate_resource_name
from .run_status import ensure_state_directory

MAX_SPRITE_FRAMES = 4096


def validate_frame_count(count: int) -> int:
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_SPRITE_FRAMES:
        raise ValidationError(f"Sprite frame count must be between 1 and {MAX_SPRITE_FRAMES}")
    return count


# Pillow is imported on first use: most commands never touch an image.
if TYPE_CHECKING:
    from PIL import Image


def _get_pillow():
    """Import Pillow, saying how to repair an installation that lacks it."""
    try:
        from PIL import Image

        return Image
    except ImportError:
        raise ImportError(
            "Pillow, which gms-mcp installs for sprite imports, is missing from this Python environment. "
            "Reinstall gms-mcp (pipx reinstall gms-mcp, or pip install --force-reinstall gms-mcp)."
        )


def _open_png(Image, source_path: Path):
    """Open a PNG, refusing any other image with a message that says what to do."""
    try:
        return Image.open(source_path, formats=["PNG"])
    except FileNotFoundError:
        raise
    except Exception as exc:
        if type(exc).__name__ != "UnidentifiedImageError":
            raise
        raise ValidationError(
            f"{source_path} is not a PNG image. GameMaker sprites import PNG files: convert it to PNG first."
        ) from None


def _strip_frame_size(
    length: int, frame_size: Optional[int], frame_count: Optional[int], *, axis: str, image_size: str
) -> int:
    """The frame size along a strip, from frame_size, frame_count, or neither (square frames)."""
    if frame_size is None and frame_count is not None:
        if length % frame_count:
            raise ValidationError(
                f"The {image_size} image is {length} px {axis}, which does not divide into {frame_count} frames; "
                f"pass frame_{'width' if axis == 'wide' else 'height'} instead."
            )
        frame_size = length // frame_count
    if frame_size is not None and frame_size > length:
        raise ValidationError(
            f"frame_{'width' if axis == 'wide' else 'height'} {frame_size} is larger than the {image_size} image, "
            "so it holds no frames."
        )
    return frame_size if frame_size is not None else 0


def detect_strip_layout(
    image_path: Path,
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
) -> Tuple[int, int, int]:
    """
    Auto-detect strip layout from an image.

    Args:
        image_path: Path to the sprite strip/sheet image
        frame_width: Optional known frame width
        frame_height: Optional known frame height

    Returns: (frame_count, frame_width, frame_height)
    """
    for dimension in (frame_width, frame_height):
        if dimension is not None and dimension <= 0:
            raise ValidationError("Frame dimensions must be positive")
    Image = _get_pillow()
    with _open_png(Image, image_path) as image:
        width, height = image.size

    if frame_width and frame_height:
        # Grid mode - both dimensions specified
        cols = width // frame_width
        rows = height // frame_height
        return validate_frame_count(cols * rows), frame_width, frame_height
    elif frame_width:
        # Horizontal strip with known frame width
        return validate_frame_count(width // frame_width), frame_width, height
    elif frame_height:
        # Vertical strip with known frame height
        return validate_frame_count(height // frame_height), width, frame_height
    else:
        # Auto-detect: assume horizontal strip with square frames
        if width > height:
            # Horizontal strip
            frame_size = height
            return validate_frame_count(width // frame_size), frame_size, frame_size
        else:
            # Vertical strip
            frame_size = width
            return validate_frame_count(height // frame_size), frame_size, frame_size


def split_strip(
    source_path: Path,
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
    layout: Literal["horizontal", "vertical", "grid"] = "horizontal",
    columns: Optional[int] = None,
    frame_count: Optional[int] = None,
    warnings: Optional[List[str]] = None,
) -> List["Image.Image"]:
    """
    Split a sprite strip/sheet into individual frames.

    Args:
        source_path: Path to source PNG strip/sheet
        frame_width: Frame width in pixels (auto-detected if None)
        frame_height: Frame height in pixels (auto-detected if None)
        layout: Strip layout - "horizontal", "vertical", or "grid"
        columns: Number of columns (required for grid layout)
        frame_count: Number of frames. A strip is divided into this many equal frames; a sheet
            keeps its first frame_count cells (the rest of its last row may be empty).
        warnings: Receives a note when part of the image falls outside every frame

    Returns: List of PIL Image objects
    """
    for dimension in (frame_width, frame_height, frame_count):
        if dimension is not None and dimension <= 0:
            raise ValidationError("Frame dimensions and frame_count must be positive")
    Image = _get_pillow()
    frames = []
    with _open_png(Image, source_path) as image:
        width, height = image.size
        image_size = f"{width}x{height}"
        leftover = None

        if layout == "grid":
            if not (frame_width and frame_height):
                raise ValidationError("Grid layout requires frame_width and frame_height")
            _strip_frame_size(width, frame_width, None, axis="wide", image_size=image_size)
            _strip_frame_size(height, frame_height, None, axis="high", image_size=image_size)
            if not columns:
                # Auto-detect columns from image width
                columns = width // frame_width

            if columns <= 0:
                raise ValidationError("Grid columns must be positive")
            rows = height // frame_height
            cells = min(columns, (width + frame_width - 1) // frame_width) * rows
            if frame_count is not None and frame_count > cells:
                raise ValidationError(
                    f"The {image_size} sheet holds {cells} frames of {frame_width}x{frame_height}, "
                    f"fewer than frame_count {frame_count}."
                )
            validate_frame_count(cells if frame_count is None else frame_count)
            for row in range(rows):
                for col in range(columns):
                    if col * frame_width >= width:
                        break
                    box = (col * frame_width, row * frame_height, (col + 1) * frame_width, (row + 1) * frame_height)
                    frames.append(image.crop(box).copy())
            if frame_count is not None:
                frames = frames[:frame_count]

        elif layout == "vertical":
            # Without frame_height or frame_count, frames are assumed square.
            frame_height = _strip_frame_size(height, frame_height, frame_count, axis="high", image_size=image_size)
            frame_height = frame_height or width
            count = height // frame_height
            validate_frame_count(count)
            if height % frame_height:
                leftover = f"{height % frame_height} px at the bottom"
            for i in range(count):
                box = (0, i * frame_height, width, (i + 1) * frame_height)
                frames.append(image.crop(box).copy())

        else:  # horizontal (default)
            # Without frame_width or frame_count, frames are assumed square.
            frame_width = _strip_frame_size(width, frame_width, frame_count, axis="wide", image_size=image_size)
            frame_width = frame_width or height
            count = width // frame_width
            validate_frame_count(count)
            if width % frame_width:
                leftover = f"{width % frame_width} px at the right"
            for i in range(count):
                box = (i * frame_width, 0, (i + 1) * frame_width, height)
                frames.append(image.crop(box).copy())

    if not frames:
        raise ValidationError("No frames detected in source image")
    if leftover is not None and warnings is not None:
        size = frames[0].size
        warnings.append(
            f"The {image_size} image is not a whole number of {size[0]}x{size[1]} frames; "
            f"{leftover} was left out. Pass frame_count (or the frame size) if the frames are not that size."
        )

    return frames


def import_strip_to_sprite(
    project_root: Path,
    sprite_name: str,
    source_path: Path,
    parent_path: str = "",
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
    layout: Literal["horizontal", "vertical", "grid"] = "horizontal",
    columns: Optional[int] = None,
    frame_count: Optional[int] = None,
) -> dict:
    """
    Import a sprite strip as a new GameMaker sprite.

    Args:
        project_root: Project root directory
        sprite_name: Name for the new sprite
        source_path: Path to source PNG strip/sheet
        parent_path: Parent folder path (e.g., "folders/Sprites.yy")
        frame_width: Frame width in pixels (auto-detected if None)
        frame_height: Frame height in pixels (auto-detected if None)
        layout: Strip layout - "horizontal", "vertical", or "grid"
        columns: Number of columns (for grid layout)
        frame_count: Number of frames (see ``split_strip``)

    Returns: Operation result dict with success, sprite_name, frame_count, frame_size, path, warnings
    """
    from .asset_types import SpriteAsset
    from .utils import update_yyp_file, validate_parent_path_for_project

    project_root = assert_project_tree_contained(Path(project_root))
    sprite_name = validate_resource_name(sprite_name, "sprite")
    source_path = Path(source_path)

    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path}")
    validate_parent_path_for_project(project_root, parent_path)
    if frame_count is not None:
        validate_frame_count(frame_count)

    # Split the source image
    warnings: List[str] = []
    frame_images = split_strip(source_path, frame_width, frame_height, layout, columns, frame_count, warnings)
    frame_count = len(frame_images)

    # Get actual frame dimensions from first frame
    actual_width, actual_height = frame_images[0].size

    # Create the sprite asset with correct frame count
    asset = SpriteAsset()
    relative_path = asset.create_files(
        project_root, sprite_name, parent_path, frame_count=frame_count, width=actual_width, height=actual_height
    )

    # Load the created .yy to get UUIDs
    yy_path = project_relative_path(relative_path, project_root=project_root, kind="sprite path")
    sprite_folder = yy_path.parent
    yy_data = load_json_loose(yy_path)

    if yy_data is None:
        raise ValidationError(f"Failed to load created sprite: {yy_path}")

    layer_uuid = validate_resource_name(yy_data["layers"][0]["name"], "sprite layer identifier")

    # Replace dummy PNGs with actual frame images
    for i, frame_image in enumerate(frame_images):
        frame_uuid = validate_resource_name(yy_data["frames"][i]["name"], "sprite frame identifier")

        # Save main PNG
        main_png = sprite_folder / f"{frame_uuid}.png"
        with BytesIO() as output:
            frame_image.save(output, "PNG")
            frame_bytes = output.getvalue()
        atomic_write_bytes(main_png, frame_bytes)

        # Save layer PNG
        layer_dir = sprite_folder / "layers" / frame_uuid
        ensure_directory(layer_dir)
        layer_png = layer_dir / f"{layer_uuid}.png"
        atomic_write_bytes(layer_png, frame_bytes)

    # Update .yyp file
    resource_entry = {"id": {"name": sprite_name, "path": relative_path}}
    if not update_yyp_file(resource_entry, project_root=project_root):
        raise ValidationError("Failed to register the imported sprite in the project")

    return {
        "success": True,
        "sprite_name": sprite_name,
        "frame_count": frame_count,
        "frame_size": (actual_width, actual_height),
        "path": str(relative_path),
        "warnings": warnings,
    }


def import_frames_to_existing_sprite(
    project_root: Path,
    sprite_path: str,
    source_path: Path,
    start_position: int = -1,
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
    layout: Literal["horizontal", "vertical", "grid"] = "horizontal",
    columns: Optional[int] = None,
    replace: bool = False,
) -> dict:
    """
    Import frames from a strip into an existing sprite.

    Args:
        project_root: Project root directory
        sprite_path: Sprite asset path
        source_path: Path to source PNG strip/sheet
        start_position: Position to insert frames (-1 = append at end)
        frame_width: Frame width in pixels
        frame_height: Frame height in pixels
        layout: Strip layout
        columns: Number of columns (for grid layout)
        replace: If True, replace existing frames instead of inserting

    Returns: Operation result dict
    """
    from .sprite_frames import add_frame, remove_frame, get_frame_count

    _get_pillow()
    project_root = assert_project_tree_contained(Path(project_root))
    project_relative_path(sprite_path, project_root=project_root, kind="sprite path")
    source_path = Path(source_path)

    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path}")

    # Split the source image
    frame_images = split_strip(source_path, frame_width, frame_height, layout, columns)
    imported_count = len(frame_images)

    existing_count = get_frame_count(project_root, sprite_path)
    final_count = imported_count if replace else existing_count + imported_count
    if final_count > MAX_SPRITE_FRAMES:
        raise ValidationError(
            f"Importing {imported_count} frame(s) into a sprite with {existing_count} would give {final_count}; "
            f"sprites are limited to {MAX_SPRITE_FRAMES} frames"
        )
    if replace:
        # Append valid new frames first, then remove old ones. A sprite must
        # always retain at least one frame, even during replacement.
        start_position = -1

    # Create a temp directory for the frame images
    import tempfile

    temporary_root = project_relative_path(".gms_mcp/tmp", project_root=project_root, kind="sprite temporary directory")
    ensure_state_directory(temporary_root)
    with tempfile.TemporaryDirectory(prefix="sprite-frames-", dir=temporary_root) as tmpdir:
        tmpdir = Path(tmpdir)

        # Save frames to temp files and add them
        for i, frame_image in enumerate(frame_images):
            temp_png = tmpdir / f"frame_{i}.png"
            frame_image.save(temp_png, "PNG")

            pos = start_position + i if start_position >= 0 else -1
            add_frame(project_root, sprite_path, position=pos, source_png=temp_png)

    if replace:
        for _ in range(existing_count):
            remove_frame(project_root, sprite_path, 0)

    return {"success": True, "imported_frames": imported_count, "sprite_path": sprite_path}
