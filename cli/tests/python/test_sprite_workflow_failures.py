"""Sprite import, asset workflow and compile-verification calls that used to fail for avoidable reasons."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from gms_helpers import sprite_import, transactions
from gms_helpers.exceptions import AssetNotFoundError, ValidationError
from gms_helpers.operation_policy import validate_project_operation
from gms_helpers.path_safety import project_relative_path
from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.utils import load_json_loose
from gms_mcp.server.results import unwrap_call_tool_result
from gms_mcp.server.validation import normalize_mcp_tool_arguments, validate_mcp_tool_arguments

PIL = pytest.importorskip("PIL.Image")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "Proj"
    create_synthetic_project(root, project_name="Proj", ide_version="2026.1.1.34")
    return root


def _png(path: Path, width: int, height: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    PIL.new("RGBA", (width, height), (255, 0, 0, 255)).save(path, "PNG")
    return path


def _sprite(root: Path, name: str = "spr_hero") -> str:
    _png(root / "art" / f"{name}.png", 32, 32)
    return sprite_import.import_strip_to_sprite(root, name, root / "art" / f"{name}.png")["path"]


def _add_folder(root: Path, name: str) -> None:
    yyp = root / "Proj.yyp"
    data = load_json_loose(yyp)
    data["Folders"].append(
        {
            "$GMFolder": "",
            "%Name": name,
            "folderPath": f"folders/{name}.yy",
            "name": name,
            "resourceType": "GMFolder",
            "resourceVersion": "2.0",
        }
    )
    yyp.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _rename_object_on_disk(root: Path, old: str, new: str) -> None:
    """Give an object a name outside the factory naming convention, as an IDE-made project has."""
    folder = root / "objects" / old
    data = load_json_loose(folder / f"{old}.yy")
    data["name"] = data["%Name"] = new
    target = root / "objects" / new
    folder.rename(target)
    (target / f"{old}.yy").unlink()
    (target / f"{new}.yy").write_text(json.dumps(data, indent=2), encoding="utf-8")
    yyp = root / "Proj.yyp"
    project_data = load_json_loose(yyp)
    for entry in project_data["resources"]:
        if entry["id"]["name"] == old:
            entry["id"] = {"name": new, "path": f"objects/{new}/{new}.yy"}
    yyp.write_text(json.dumps(project_data, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Argument spellings
# ---------------------------------------------------------------------------


def test_absolute_png_inside_project_becomes_project_relative(project):
    png = _png(project / "art" / "strip.png", 64, 32)
    arguments = {"name": "spr_new", "source": str(png), "project_root": str(project)}
    normalize_mcp_tool_arguments("gm_sprite_import_strip", arguments)
    assert arguments["source"] == "art/strip.png"
    assert validate_mcp_tool_arguments("gm_sprite_import_strip", arguments) == []


def test_png_outside_project_is_refused_with_what_to_do(project, tmp_path):
    outside = _png(tmp_path / "elsewhere.png", 32, 32)
    arguments = {"name": "spr_new", "source": str(outside), "project_root": str(project)}
    normalize_mcp_tool_arguments("gm_sprite_import_strip", arguments)
    errors = validate_mcp_tool_arguments("gm_sprite_import_strip", arguments)
    assert [error["field"] for error in errors] == ["source"]
    assert "copy the PNG into the project folder" in errors[0]["message"]


def test_sprite_path_accepts_name_and_backslashes(project):
    path = _sprite(project)
    for spelling in ("spr_hero", "sprites\\spr_hero\\spr_hero.yy", str(project / path)):
        arguments = {"sprite_path": spelling, "project_root": str(project)}
        normalize_mcp_tool_arguments("gm_sprite_add_frame", arguments)
        assert arguments["sprite_path"] == path
        assert validate_mcp_tool_arguments("gm_sprite_add_frame", arguments) == []


def test_safe_delete_takes_a_yy_path_as_the_asset_name(project):
    _sprite(project)
    arguments = {"asset_type": "sprite", "asset_name": "sprites/spr_hero/spr_hero.yy", "project_root": str(project)}
    normalize_mcp_tool_arguments("gm_safe_delete", arguments)
    assert arguments["asset_name"] == "spr_hero"


def test_safe_delete_ignores_naming_convention_for_existing_assets(project):
    from gms_helpers.assets import ObjectAsset
    from gms_helpers.utils import update_yyp_file

    ObjectAsset().create_files(project, "o_enemy", "")
    update_yyp_file({"id": {"name": "o_enemy", "path": "objects/o_enemy/o_enemy.yy"}}, project_root=project)
    _rename_object_on_disk(project, "o_enemy", "obj_enemy")
    arguments = {"asset_type": "object", "asset_name": "obj_enemy", "dry_run": True, "project_root": str(project)}
    assert validate_mcp_tool_arguments("gm_safe_delete", arguments) == []
    # A new name still follows the convention, and the error says where it is set.
    rename = {"asset_path": "objects/obj_enemy/obj_enemy.yy", "new_name": "foe", "project_root": str(project)}
    errors = validate_mcp_tool_arguments("gm_workflow_rename", rename)
    assert any(".gms-mcp.json" in error["message"] for error in errors)


def test_rename_to_same_name_in_other_case_is_refused_with_advice(project):
    path = _sprite(project)
    errors = validate_mcp_tool_arguments(
        "gm_workflow_rename", {"asset_path": path, "new_name": "spr_HERO", "project_root": str(project)}
    )
    assert any("only changes letter case" in error["message"] for error in errors)
    from gms_helpers.workflow import rename_asset

    with pytest.raises(ValidationError, match="already has that name"):
        rename_asset(project, path, "spr_hero")


def test_rename_and_duplicate_of_missing_asset_say_so(project):
    from gms_helpers.workflow import duplicate_asset, rename_asset

    with pytest.raises(AssetNotFoundError, match="No asset at 'sprites/spr_gone/spr_gone.yy'"):
        rename_asset(project, "sprites/spr_gone/spr_gone.yy", "spr_back")
    with pytest.raises(AssetNotFoundError, match="gm_list_assets"):
        duplicate_asset(project, "sprites/spr_gone/spr_gone.yy", "spr_back")


def test_backslash_paths_get_a_separator_message(project):
    with pytest.raises(ValidationError, match="use forward slashes, as in sprites/spr_a/spr_a.yy"):
        project_relative_path("sprites\\spr_a\\spr_a.yy", project_root=project, kind="sprite path")
    with pytest.raises(ValidationError, match="without traversal"):
        project_relative_path("..\\outside.yy", project_root=project)


def test_folder_path_passes_operation_policy(project):
    validate_project_operation(project, {"asset_type": "folder", "asset_name": "folders/Sprites.yy"})
    with pytest.raises(ValidationError):
        validate_project_operation(project, {"asset_type": "folder", "asset_name": "../folders/Sprites.yy"})


# ---------------------------------------------------------------------------
# Strip import
# ---------------------------------------------------------------------------


def test_frame_count_divides_a_strip(project):
    _png(project / "art" / "walk.png", 100, 20)
    result = sprite_import.import_strip_to_sprite(project, "spr_walk", project / "art" / "walk.png", frame_count=4)
    assert result["frame_count"] == 4
    assert result["frame_size"] == (25, 20)
    assert result["warnings"] == []


def test_frame_count_that_does_not_divide_is_refused(project):
    source = _png(project / "art" / "walk.png", 100, 20)
    with pytest.raises(ValidationError, match="does not divide into 3 frames"):
        sprite_import.split_strip(source, frame_count=3)


def test_leftover_pixels_are_reported(project):
    source = _png(project / "art" / "walk.png", 110, 20)
    warnings = []
    frames = sprite_import.split_strip(source, warnings=warnings)
    assert len(frames) == 5
    assert warnings == [
        "The 110x20 image is not a whole number of 20x20 frames; 10 px at the right was left out. "
        "Pass frame_count (or the frame size) if the frames are not that size."
    ]


def test_frame_larger_than_image_is_refused(project):
    source = _png(project / "art" / "one.png", 32, 32)
    with pytest.raises(ValidationError, match="frame_width 64 is larger than the 32x32 image"):
        sprite_import.split_strip(source, frame_width=64)


def test_grid_frame_count_keeps_first_cells(project):
    source = _png(project / "art" / "sheet.png", 64, 64)
    frames = sprite_import.split_strip(source, 32, 32, "grid", frame_count=3)
    assert len(frames) == 3
    with pytest.raises(ValidationError, match="holds 4 frames"):
        sprite_import.split_strip(source, 32, 32, "grid", frame_count=5)


def test_non_png_source_is_refused_as_such(project):
    source = project / "art" / "photo.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    PIL.new("RGB", (8, 8)).save(source, "JPEG")
    with pytest.raises(ValidationError, match="is not a PNG image"):
        sprite_import.split_strip(source)


def test_missing_pillow_says_to_reinstall(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    with pytest.raises(ImportError, match="Reinstall gms-mcp"):
        sprite_import._get_pillow()


def test_out_of_range_swap_frame_is_a_validation_error(project):
    from gms_helpers.workflow import swap_sprite_png

    path = _sprite(project)
    png = _png(project / "art" / "frame.png", 32, 32)
    with pytest.raises(ValidationError, match="Invalid frame_index 3"):
        swap_sprite_png(project, path, png, frame_index=3)


# ---------------------------------------------------------------------------
# Safe delete
# ---------------------------------------------------------------------------


def test_safe_delete_removes_an_empty_folder(project):
    from gms_helpers.workflow import safe_delete_asset

    _add_folder(project, "Empty")
    preview = safe_delete_asset(project, "folder", "Empty", dry_run=True)
    assert preview["ok"] and preview["asset_path"] == "folders/Empty.yy"
    result = safe_delete_asset(project, "folder", "folders/Empty.yy", dry_run=False)
    assert result["deleted"]
    paths = [folder["folderPath"] for folder in load_json_loose(project / "Proj.yyp")["Folders"]]
    assert "folders/Empty.yy" not in paths


def test_safe_delete_refuses_a_folder_with_contents(project):
    from gms_helpers.workflow import safe_delete_asset

    _sprite(project)
    result = safe_delete_asset(project, "folder", "Sprites", dry_run=False, force=True)
    assert not result["deleted"]
    assert "is not empty" in result["error"]
    assert [item["asset_name"] for item in result["dependencies"]] == ["spr_hero"]


def test_safe_delete_names_the_asset_that_exists(project):
    from gms_helpers.workflow import safe_delete_preflight

    _sprite(project)
    wrong_type = safe_delete_preflight(project, "object", "spr_hero")
    assert "pass asset_type='sprite'" in wrong_type["error"]
    wrong_case = safe_delete_preflight(project, "sprite", "SPR_HERO")
    assert "did you mean 'spr_hero'" in wrong_case["error"]


# ---------------------------------------------------------------------------
# Compile verification
# ---------------------------------------------------------------------------

_ERROR = "scripts/scr_broken/scr_broken.gml:2: unexpected symbol"


def _compile(ok: bool, errors=(), toolchain_missing=False):
    return {"ok": ok, "error_lines": list(errors), "toolchain_missing": toolchain_missing, "mode": "compile"}


@pytest.fixture
def server(project, monkeypatch):
    monkeypatch.setenv("GMS_MCP_POST_MUTATION_VERIFY", "smart")
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "all")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(project))
    from gms_mcp.gamemaker_mcp_server import build_server

    mcp = build_server()

    def call(tool, arguments):
        return unwrap_call_tool_result(asyncio.run(mcp.call_tool(tool, {**arguments, "project_root": str(project)})))

    return call


def test_compile_errors_the_project_already_had_do_not_block_a_change(project, server, monkeypatch):
    calls = []

    def compile_verify(root, **_kwargs):
        calls.append(root)
        return _compile(False, [_ERROR])

    monkeypatch.setattr(transactions, "compile_verify_project", compile_verify)
    result = server("gm_create_script", {"name": "scr_new"})
    assert result["ok"], result
    assert (project / "scripts" / "scr_new").is_dir()
    # After the mutation, once for the restored project, once more for the repeated mutation.
    assert len(calls) == 3
    assert any("same errors" in warning for warning in result["transaction"]["warnings"])

    # The next change is judged against the errors on record, with one compile.
    calls.clear()
    second = server("gm_create_script", {"name": "scr_next"})
    assert second["ok"], second
    assert len(calls) == 1


def test_compile_errors_a_change_introduced_are_named_and_rolled_back(project, server, monkeypatch):
    results = iter([_compile(False, [_ERROR]), _compile(True)])
    monkeypatch.setattr(transactions, "compile_verify_project", lambda root, **_kwargs: next(results))
    result = server("gm_create_script", {"name": "scr_new"})
    assert not result["ok"]
    assert "Errors this change introduced: " + _ERROR in result["error"]
    assert not (project / "scripts" / "scr_new").exists()


def test_missing_toolchain_keeps_the_change_and_marks_it_pending(project, server, monkeypatch):
    monkeypatch.setattr(
        transactions, "compile_verify_project", lambda root, **_kwargs: _compile(False, toolchain_missing=True)
    )
    result = server("gm_create_script", {"name": "scr_new"})
    assert result["ok"], result
    assert (project / "scripts" / "scr_new").is_dir()
    assert any("no GameMaker runtime or licence" in warning for warning in result["transaction"]["warnings"])
    assert result["transaction"]["pending_compile_verification"]["required"]


def test_compile_error_lines_are_read_from_both_log_styles():
    log = "\n".join(
        [
            "[BUILD] Compiling project for macOS (VM)...",
            "scripts/scr_b/scr_b.gml:2: malformed assignment statement",
            "Error : gml_Script_scr_b at line 2 : unexpected symbol",
            "[ERROR] The compiler reported 2 errors. Fix them and build again.",
        ]
    )
    assert transactions._compile_error_lines(log, 1, False) == [
        "Error : gml_Script_scr_b at line 2 : unexpected symbol",
        "scripts/scr_b/scr_b.gml:2: malformed assignment statement",
    ]
    # A failure that names no compiler error is described by how it ended.
    assert transactions._compile_error_lines("Igor crashed", 3, False) == ["compile exited with code 3"]
    assert transactions._compile_error_lines("", -9, True) == ["compile timed out"]
