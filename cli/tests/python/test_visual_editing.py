"""Room PNGs and reversible edits through the MCP boundary."""

import asyncio
import base64
import io

from PIL import Image
import pytest

from gms_helpers.assets import SpriteAsset, ObjectAsset, TileSetAsset
from gms_helpers.room_instance_helper import add_instance
from gms_helpers.room_layer_helper import create_layer_data
from gms_helpers.room_preview import Renderer, _encode
from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.tilemap_codec import encode_tile, write_layer_tiles
from gms_helpers.utils import load_json_loose, save_json_loose, update_yyp_file
from gms_mcp.gamemaker_mcp_server import build_server
from gms_mcp.server.results import unwrap_call_tool_result

ROOM = "r_mcp_smoke"
SPR = "spr_demo"
OBJ = "o_demo"
RED = (255, 0, 0, 255)
BLUE = (0, 0, 255, 255)
BLACK = (0, 0, 0, 255)
CYAN = (55, 228, 255, 255)
CAMERA = dict(
    room_name=ROOM,
    index=2,
    enabled=True,
    visible=True,
    camera=[10, 10, 100, 60],
    viewport=[0, 0, 200, 120],
    follow=OBJ,
    border=[4, 5],
    speed=[-1, 2],
)


def register(root, asset, name, **kwargs):
    path = asset.create_files(root, name, "", **kwargs)
    ref = {"name": name, "path": path}
    assert update_yyp_file({"id": ref}, project_root=root)
    return ref


@pytest.fixture
def game(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "Demo Game"
    create_synthetic_project(root, project_name="practice", ide_version="2024.14.3.217")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "assets,rooms,changes")
    monkeypatch.setenv("GMS_MCP_POST_MUTATION_VERIFY", "off")
    sprite = root / register(root, SpriteAsset(), SPR, width=8, height=6, frame_count=2)["path"]
    frames = []
    for i, frame in enumerate(load_json_loose(sprite)["frames"]):
        png = sprite.parent / (frame["name"] + ".png")
        image = Image.new("RGBA", (8, 6))
        if i == 0:
            image.paste(RED, (1, 1, 3, 4))
            image.putpixel((7, 0), (10, 10, 10, 20))
        else:
            image.paste(BLUE, (3, 2, 6, 5))
        image.save(png)
        frames.append(png)
    register(root, ObjectAsset(), OBJ, sprite_id=SPR)
    inst = add_instance(ROOM, OBJ, 32, 24, project_root=root)
    room = root / f"rooms/{ROOM}/{ROOM}.yy"
    return root, build_server(), room, sprite, inst, frames


def call(server, tool, /, ok=True, png=False, **args):
    raw = asyncio.run(server.call_tool("gm_" + tool, args))
    data = unwrap_call_tool_result(raw)
    assert data["ok"] is ok, data
    images = [c for c in raw.content if c.type == "image"]
    if not png:
        assert not images
        return data
    assert len(images) == 1 and images[0].mime_type == "image/png"
    return data, Image.open(io.BytesIO(base64.b64decode(images[0].data)))


def test_batch(game):
    root, server, room, sprite, inst, frames = game
    original = load_json_loose(room)
    placement = original["layers"][0]["instances"][0]
    placement["hasCreationCode"] = True
    save_json_loose(room, original)
    code = room.parent / f"InstanceCreationCode_{inst}.gml"
    code.write_bytes(b"demo = 42;")
    before = {p: p.read_bytes() for p in (room, sprite, code, *frames)}
    actions = [
        (
            "room_instance_modify",
            dict(room_name=ROOM, instance_id=inst, x=64, y=50, scale_x=-2, scale_y=3, rotation=90),
        ),
        ("room_camera_set", CAMERA),
        ("sprite_origin_set", dict(sprite_name=SPR, origin="middle_center")),
        ("sprite_mask_set", dict(sprite_name=SPR, mode="automatic", tolerance=20)),
    ]
    for tool, args in actions:
        result = call(server, tool, **args)
        assert result["dry_run"] and result["before"] != result["after"]
    steps = [{"tool": "gm_" + name, "arguments": args} for name, args in actions]
    preview, staged = call(server, "change_preview", steps=steps, preview_room=ROOM, png=True)
    assert staged.getpixel((10, 10)) == CYAN and staged.getpixel((64, 50)) == (255, 81, 133, 255)
    assert all(p.read_bytes() == v for p, v in before.items())
    assert call(server, "change_history")["changes"] == []
    key = preview["change_id"]
    call(server, "change_apply", change_id=key)
    actual = load_json_loose(room)
    assert actual["instanceCreationOrder"] == original["instanceCreationOrder"]
    assert actual["layers"][0]["instances"] == [
        {**placement, "x": 64, "y": 50, "scaleX": -2, "scaleY": 3, "rotation": 90}
    ]
    assert actual["views"][1] == original["views"][1]
    view = actual["views"][2]
    assert view["objectId"]["name"] == OBJ and view["wport"] == 200 and view["vborder"] == 5 and view["vspeed"] == 2
    data = load_json_loose(sprite)
    assert data["origin"] == 4 and (data["sequence"]["xorigin"], data["sequence"]["yorigin"]) == (4, 3)
    assert [data["bbox_" + k] for k in ("left", "top", "right", "bottom")] == [1, 1, 5, 4]
    report, image = call(server, "room_preview", room_name=ROOM, png=True, show_masks=True)
    assert report["cameras"] == [
        {"index": 2, "camera": CAMERA["camera"], "viewport": CAMERA["viewport"], "follow": OBJ}
    ]
    assert staged.tobytes() == image.tobytes()
    assert (255, 204, 66, 255) in set(image.crop((53, 40, 74, 61)).get_flattened_data())
    _, plain = call(server, "room_preview", room_name=ROOM, png=True, show_cameras=False)
    assert plain.getpixel((10, 10)) == BLACK and plain.getpixel((60, 46)) == RED
    code.write_bytes(b"demo = 99;")
    server = build_server()
    call(server, "change_undo", change_id=key)
    assert room.read_bytes() == before[room] and sprite.read_bytes() == before[sprite]
    assert code.read_bytes() == b"demo = 99;"
    call(server, "change_redo", change_id=key)
    assert load_json_loose(room) == actual
    assert all(p.read_bytes() == before[p] for p in frames)


def test_background_tiles_and_visibility(game):
    root, server, room, sprite, inst, frames = game
    ts = register(root, TileSetAsset(), "ts_demo", sprite_id=SPR, tile_width=4, tile_height=3)
    layer = create_layer_data(
        "Tiles", "tile", 25, tileset={"reference": ts, "tile_width": 4, "tile_height": 3, "columns": 3, "rows": 1}
    )
    layer.update(x=12, y=15)
    write_layer_tiles(layer["tiles"], [1, encode_tile(1, mirror=True), encode_tile(1, flip=True, rotate=True)])
    data = load_json_loose(room)
    data["layers"][1]["colour"] = 0xFF302010
    data["layers"].append(layer)
    data["layers"][0]["instances"][0]["imageIndex"] = 1
    save_json_loose(room, data)
    art = Image.new("RGBA", (8, 6))
    art.putpixel((4, 0), RED)
    art.save(frames[0])
    report, image = call(server, "room_preview", room_name=ROOM, png=True)
    assert image.size == (640, 360) and report["tiles"] == 3
    assert image.getpixel((12, 15)) == image.getpixel((19, 15)) == RED
    assert image.getpixel((16, 15)) == (16, 32, 48, 255)
    assert image.getpixel((35, 26)) == BLUE
    data["layers"][2]["visible"] = False
    data["layers"][1].update(spriteId={"name": SPR}, colour=0xFFFFFFFF, htiled=True, vtiled=True)
    data["roomSettings"].update(Width=64, Height=64)
    save_json_loose(room, data)
    report, image = call(server, "room_preview", room_name=ROOM, png=True)
    assert report["tiles"] == 0 and image.getpixel((12, 6)) == RED
    data["layers"][1]["stretch"] = True
    save_json_loose(room, data)
    _, image = call(server, "room_preview", room_name=ROOM, png=True)
    assert image.getpixel((33, 2)) == RED


def test_preview_layers_and_limits(game):
    root, server, room, sprite, inst, frames = game
    data = load_json_loose(room)
    data["layers"][0]["instances"][0].pop("objectId")
    data["layers"].append(
        {"resourceType": "GMRAssetLayer", "depth": 10, "assets": [{"x": 10, "y": 7, "spriteId": {"name": SPR}}, {}]}
    )
    data["layers"].append({"resourceType": "GMREffectLayer"})
    save_json_loose(room, data)
    report, image = call(server, "room_preview", room_name=ROOM, png=True)
    assert (
        len(report["warnings"]) == 3
        and image.getpixel((11, 8)) == RED
        and image.getpixel((32, 24)) == (255, 81, 133, 255)
    )
    _, small = call(server, "room_preview", room_name=ROOM, max_size=320, png=True)
    assert small.size == (320, 180)
    assert _encode(image, 500)[1][0] < 640
    call(server, "room_preview", room_name=ROOM, max_size=2050, ok=False)
    art = Renderer(root, ROOM, 640, False)
    art.pixels = 48_000_001
    with pytest.raises(ValueError, match="budget"):
        art.frame({"name": SPR})
    art.draws = 250_000
    with pytest.raises(ValueError, match="budget"):
        art.blit(image, 0, 0)


def test_sprite_edits_and_stale_frame(game):
    root, server, room, sprite, inst, frames = game
    args = dict(sprite_name=SPR, dry_run=False)
    call(server, "sprite_origin_set", **args, origin="custom", x=-7, y=9)
    assert load_json_loose(sprite)["sequence"]["xorigin"] == -7
    call(server, "sprite_mask_set", **args, mode="manual", bounds=[0, 0, 0, 0])
    assert load_json_loose(sprite)["bboxMode"] == 2
    call(server, "sprite_mask_set", **args, mode="full")
    assert load_json_loose(sprite)["bbox_right"] == 7
    start = sprite.read_bytes()
    for values in (
        {"mode": "manual"},
        {"mode": "manual", "bounds": [1, 1, 8, 5]},
        {"mode": "automatic", "tolerance": 255},
        {"mode": "automatic", "tolerance": -1},
        {"mode": "full", "bounds": [0, 0, 0, 0]},
    ):
        call(server, "sprite_mask_set", **args, **values, ok=False)
    for values in ({"origin": "custom", "x": 1}, {"origin": "top_right", "x": 0}):
        call(server, "sprite_origin_set", **args, **values, ok=False)
    preview = call(
        server,
        "change_preview",
        steps=[{"tool": "gm_sprite_mask_set", "arguments": {"mode": "automatic", "sprite_name": SPR}}],
    )
    Image.new("RGBA", (8, 6), RED).save(frames[1])
    assert (
        frames[1].relative_to(root).as_posix()
        in call(server, "change_apply", change_id=preview["change_id"], ok=False)["conflicts"]
    )
    assert start == sprite.read_bytes()
    Image.new("RGBA", (1, 1)).save(frames[1])
    call(server, "sprite_mask_set", **args, mode="automatic", ok=False)


def test_validation_and_policy(game, monkeypatch):
    root, server, room, sprite, inst, frames = game
    start = room.read_bytes()
    for values in (
        {},
        {"index": 8, "enabled": True},
        {"camera": [0, 0, 1, -1]},
        {"border": [-1, 1]},
        {"follow": "o_unknown"},
    ):
        call(server, "room_camera_set", room_name=ROOM, dry_run=False, ok=False, **values)
    for values in ({"instance_id": inst}, {"instance_id": "missing", "x": 2}):
        call(server, "room_instance_modify", room_name=ROOM, dry_run=False, ok=False, **values)
    assert room.read_bytes() == start
    call(server, "room_camera_set", **CAMERA, dry_run=False)
    call(server, "room_camera_set", room_name=ROOM, index=2, follow="", dry_run=False)
    view = load_json_loose(room)["views"][2]
    assert view["objectId"] is None and view["hview"] == 60
    data = load_json_loose(room)
    data["views"][0]["inherit"] = True
    data["layers"][0]["instances"][0]["frozen"] = True
    save_json_loose(room, data)
    call(server, "room_camera_set", room_name=ROOM, enabled=True, ok=False)
    call(server, "room_instance_modify", room_name=ROOM, instance_id=inst, x=1, ok=False)
    monkeypatch.setenv("GMS_MCP_REQUIRE_DRY_RUN", "1")
    call(server, "room_camera_set", **CAMERA, dry_run=False, ok=False)
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "assets,changes")
    call(
        build_server(),
        "change_preview",
        steps=[{"tool": "gm_sprite_mask_set", "arguments": {"sprite_name": SPR, "mode": "full"}}],
        preview_room=ROOM,
        ok=False,
    )


def test_direct_history_and_malformed_inputs(game):
    root, server, room, sprite, inst, frames = game
    original = sprite.read_bytes()
    call(server, "sprite_mask_set", sprite_name=SPR, mode="automatic", dry_run=False)
    key = call(server, "change_history")["changes"][0]["change_id"]
    call(server, "change_undo", change_id=key)
    assert sprite.read_bytes() == original
    frames[0].write_bytes(b"invalid")
    call(server, "room_preview", room_name=ROOM, ok=False)
    call(server, "change_redo", change_id=key, ok=False)
    call(server, "sprite_mask_set", sprite_name=SPR, mode="automatic", dry_run=False, ok=False)
    assert sprite.read_bytes() == original
    data = load_json_loose(sprite)
    data["frames"] = []
    save_json_loose(sprite, data)
    call(server, "room_preview", room_name=ROOM, ok=False)
    data["type"] = 2
    save_json_loose(sprite, data)
    call(server, "sprite_origin_set", sprite_name=SPR, origin="top_left", ok=False)


def test_staged_art_change_and_nested_layers(game):
    root, server, room, sprite, inst, frames = game
    data = load_json_loose(room)
    layer = data["layers"].pop(0)
    group = {"resourceType": "GMRLayer", "name": "group", "visible": False, "layers": [layer]}
    data["layers"].append(group)
    save_json_loose(room, data)
    report, _ = call(server, "room_preview", room_name=ROOM, png=True)
    assert not report["instances"]
    group["visible"] = True
    save_json_loose(room, data)
    before = room.read_bytes()
    args = {"room_name": ROOM, "instance_id": inst, "y": 76}
    staged, _ = call(
        server,
        "change_preview",
        steps=[{"tool": "gm_room_instance_modify", "arguments": args}],
        preview_room=ROOM,
        png=True,
    )
    Image.new("RGBA", (8, 6), BLUE).save(frames[0])
    failure = call(server, "change_apply", change_id=staged["change_id"], ok=False)
    assert frames[0].relative_to(root).as_posix() in failure["conflicts"] and room.read_bytes() == before


def test_room_draw_limits_and_tint(game):
    root, server, room, sprite, inst, frames = game
    renderer = Renderer(root, ROOM, 1280, False)
    solid = Image.new("RGBA", (2, 2), "white")
    renderer.blit(solid, 0, 0, colour=0xFF0000FF)
    renderer.blit(solid, 0, 0, sx=0)
    renderer.blit(solid, 900, 900)
    assert renderer.canvas.getpixel((0, 0)) == RED
    with pytest.raises(ValueError, match="budget"):
        _encode(solid, 10)
    data = load_json_loose(room)
    data["roomSettings"]["Width"] = 0
    save_json_loose(room, data)
    call(server, "room_preview", room_name=ROOM, ok=False)
