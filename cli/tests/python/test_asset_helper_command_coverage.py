#!/usr/bin/env python3
"""Focused coverage tests for gms_helpers.asset_helper."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import asset_helper
from gms_helpers.auto_maintenance import MaintenanceResult
from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.exceptions import AssetNotFoundError, GMSError, ProjectNotFoundError


def _capture_output(func, *args, **kwargs):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        result = func(*args, **kwargs)
    return result, buffer.getvalue()


def _maintenance_result(missing_assets=()):
    result = MaintenanceResult()
    result.set_orphan_data([], list(missing_assets))
    return result


def _create_args(name: str, **overrides):
    defaults = {
        "name": name,
        "parent_path": "folders/Test.yy",
        "skip_maintenance": False,
        "no_auto_fix": False,
        "maintenance_verbose": True,
        "constructor": False,
        "sprite_id": None,
        "parent_object": None,
        "frame_count": 1,
        "width": 1024,
        "height": 768,
        "path": "folders/Test Folder.yy",
        "font_name": "Arial",
        "size": 12,
        "bold": False,
        "italic": False,
        "aa_level": 1,
        "uses_sdf": True,
        "shader_type": 1,
        "curve_type": "linear",
        "channel_name": "curve",
        "volume": 1.0,
        "pitch": 1.0,
        "sound_type": 0,
        "bitrate": 128,
        "sample_rate": 44100,
        "format": 2,
        "closed": False,
        "precision": 4,
        "path_type": "straight",
        "tile_width": 32,
        "tile_height": 32,
        "tile_xsep": 0,
        "tile_ysep": 0,
        "tile_xoff": 0,
        "tile_yoff": 0,
        "length": 60.0,
        "playback_speed": 30.0,
        "content": "hello",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestGameMakerContext(unittest.TestCase):
    def test_validate_gamemaker_context_from_subdirectory_prints_guidance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "demo.yyp").write_text("{}", encoding="utf-8")
            for folder in ("objects", "sprites", "scripts", "rooms"):
                (root / folder).mkdir()
            subdir = root / "scripts" / "nested"
            subdir.mkdir(parents=True)

            with patch("gms_helpers.asset_cli.context.Path.cwd", return_value=subdir):
                result, output = _capture_output(asset_helper.validate_gamemaker_context)

        self.assertEqual(result, root)
        self.assertIn("GameMaker project found at", output)
        self.assertIn(str(root), output)

    def test_validate_gamemaker_context_rejects_non_project_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            outside = Path(temp_dir)
            with patch("gms_helpers.asset_cli.context.Path.cwd", return_value=outside):
                with self.assertRaises(asset_helper.GameMakerContextError):
                    asset_helper.validate_gamemaker_context()

    def test_validate_gamemaker_context_rejects_missing_standard_directories(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "demo.yyp").write_text("{}", encoding="utf-8")

            with patch("gms_helpers.asset_cli.context.Path.cwd", return_value=root):
                with self.assertRaises(asset_helper.GameMakerContextError):
                    asset_helper.validate_gamemaker_context()

    def test_validate_asset_directory_structure_wraps_context_error(self):
        with patch(
            "gms_helpers.asset_cli.context.validate_gamemaker_context",
            side_effect=asset_helper.GameMakerContextError("bad context"),
        ):
            with self.assertRaises(ProjectNotFoundError) as error:
                asset_helper.validate_asset_directory_structure()

        self.assertIn("Navigate to your GameMaker project directory", str(error.exception))


class TestCreateCommands(unittest.TestCase):
    def _make_project(self, root: Path) -> Path:
        for folder in ("objects", "sprites", "scripts", "rooms", "folders"):
            (root / folder).mkdir(parents=True, exist_ok=True)
        (root / "demo.yyp").write_text(
            json.dumps(
                {
                    "resources": [],
                    "Folders": [
                        {
                            "$GMFolder": "",
                            "%Name": "Test",
                            "folderPath": "folders/Test.yy",
                            "name": "Test",
                            "resourceType": "GMFolder",
                            "resourceVersion": "2.0",
                        },
                        {
                            "$GMFolder": "",
                            "%Name": "Rooms",
                            "folderPath": "folders/Rooms.yy",
                            "name": "Rooms",
                            "resourceType": "GMFolder",
                            "resourceVersion": "2.0",
                        },
                    ],
                    "RoomOrderNodes": [],
                }
            ),
            encoding="utf-8",
        )
        return root

    def test_create_room_appends_room_order_node(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = self._make_project(Path(temp_dir))
            args = _create_args(
                "r_first", parent_path="folders/Rooms.yy", skip_maintenance=True, project_root=str(root)
            )
            result, _output = _capture_output(asset_helper.create_room, args)
            project = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))

        self.assertTrue(result)
        self.assertEqual(
            project["RoomOrderNodes"], [{"roomId": {"name": "r_first", "path": "rooms/r_first/r_first.yy"}}]
        )

    def test_create_script_success_covers_validation_and_maintenance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = self._make_project(Path(temp_dir))
            old_cwd = Path.cwd()
            os.chdir(root)
            try:
                args = _create_args("PlayerData", constructor=True, project_root=str(root))
                result, output = _capture_output(asset_helper.create_script, args)
            finally:
                os.chdir(old_cwd)

            self.assertTrue(result)
            self.assertIn("Script 'PlayerData' created successfully", output)
            self.assertTrue((root / "scripts" / "playerdata" / "PlayerData.yy").is_file())
            gml = (root / "scripts" / "playerdata" / "PlayerData.gml").read_text(encoding="utf-8")
            self.assertIn("constructor", gml)
            project = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))
            self.assertIn(
                {"id": {"name": "PlayerData", "path": "scripts/playerdata/PlayerData.yy"}},
                project["resources"],
            )

    def test_create_asset_wrappers_success_paths(self):
        cases = [
            (
                asset_helper.create_sprite,
                "spr_player",
                "sprites/spr_player/spr_player.yy",
                {"frame_count": 4},
                "Sprite 'spr_player' created successfully with 4 frames",
            ),
            (
                asset_helper.create_sprite,
                "spr_tiles",
                "sprites/spr_tiles/spr_tiles.yy",
                {"frame_count": 1},
                "Sprite 'spr_tiles' created successfully",
            ),
            (
                asset_helper.create_object,
                "o_actor",
                "objects/o_actor/o_actor.yy",
                {},
                "Object 'o_actor' created successfully",
            ),
            (
                asset_helper.create_object,
                "o_player",
                "objects/o_player/o_player.yy",
                {"sprite_id": "spr_player", "parent_object": "o_actor"},
                "Object 'o_player' created successfully",
            ),
            (
                asset_helper.create_room,
                "r_level",
                "rooms/r_level/r_level.yy",
                {"width": 1920, "height": 1080},
                "Room 'r_level' created successfully",
            ),
            (
                asset_helper.create_font,
                "fnt_ui",
                "fonts/fnt_ui/fnt_ui.yy",
                {"font_name": "Futura", "size": 24, "bold": True, "italic": True, "aa_level": 2, "uses_sdf": False},
                "Font 'fnt_ui' created successfully",
            ),
            (
                asset_helper.create_shader,
                "sh_blur",
                "shaders/sh_blur/sh_blur.yy",
                {"shader_type": 2},
                "Shader 'sh_blur' created successfully",
            ),
            (
                asset_helper.create_animcurve,
                "curve_ease",
                "animcurves/curve_ease/curve_ease.yy",
                {"curve_type": "ease_in", "channel_name": "bounce"},
                "Animation curve 'curve_ease' created successfully",
            ),
            (
                asset_helper.create_sound,
                "snd_boom",
                "sounds/snd_boom/snd_boom.yy",
                {"volume": 0.7, "pitch": 1.2, "sound_type": 2, "bitrate": 192, "sample_rate": 22050, "format": 1},
                "Sound 'snd_boom' created successfully",
            ),
            (
                asset_helper.create_path,
                "pth_patrol",
                "paths/pth_patrol/pth_patrol.yy",
                {"closed": True, "precision": 8, "path_type": "circle"},
                "Path 'pth_patrol' created successfully",
            ),
            (
                asset_helper.create_tileset,
                "ts_world",
                "tilesets/ts_world/ts_world.yy",
                {
                    "tile_width": 16,
                    "tile_height": 24,
                    "tile_xsep": 1,
                    "tile_ysep": 2,
                    "tile_xoff": 3,
                    "tile_yoff": 4,
                    "sprite_id": "spr_tiles",
                },
                "Tileset 'ts_world' created successfully",
            ),
            (
                asset_helper.create_timeline,
                "tl_intro",
                "timelines/tl_intro/tl_intro.yy",
                {},
                "Timeline 'tl_intro' created successfully",
            ),
            (
                asset_helper.create_sequence,
                "seq_intro",
                "sequences/seq_intro/seq_intro.yy",
                {"length": 120.0, "playback_speed": 60.0},
                "Sequence 'seq_intro' created successfully",
            ),
            (
                asset_helper.create_note,
                "Design Notes",
                "notes/design notes/Design Notes.yy",
                {"content": "Initial design"},
                "Note 'Design Notes' created successfully",
            ),
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            root = self._make_project(Path(temp_dir))
            old_cwd = Path.cwd()
            os.chdir(root)
            try:
                for func, name, expected_rel, extra, success_text in cases:
                    with self.subTest(case=f"{func.__name__}:{name}"):
                        args = _create_args(name, project_root=str(root), skip_maintenance=True, **extra)
                        result, output = _capture_output(func, args)
                        self.assertTrue(result, output)
                        self.assertIn(success_text, output)
                        self.assertTrue((root / expected_rel).is_file())
            finally:
                os.chdir(old_cwd)

            project = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))
            registered = {entry["id"]["name"]: entry["id"]["path"] for entry in project["resources"]}
            for _func, name, expected_rel, _extra, _text in cases:
                self.assertEqual(registered.get(name), expected_rel)

    def test_create_folder_success(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = self._make_project(Path(temp_dir))
            old_cwd = Path.cwd()
            os.chdir(root)
            try:
                args = _create_args("Utility", path="folders/Utility.yy", project_root=str(root))
                result, output = _capture_output(asset_helper.create_folder, args)
            finally:
                os.chdir(old_cwd)

            self.assertTrue(result)
            self.assertIn("Folder 'Utility' created at logical path", output)
            project = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))
            folder_paths = [folder["folderPath"] for folder in project["Folders"]]
            self.assertIn("folders/Utility.yy", folder_paths)

    def test_create_wrapper_returns_false_on_failed_yyp_update(self):
        args = _create_args("spr_fail")
        with (
            patch("gms_helpers.asset_cli.create.validate_asset_directory_structure", return_value=Path("/tmp/project")),
            patch(
                "gms_helpers.asset_creation_flow.run_auto_maintenance",
                side_effect=[_maintenance_result(), _maintenance_result()],
            ),
            patch("gms_helpers.asset_creation_flow.validate_asset_creation_safe", return_value=True),
            patch("gms_helpers.asset_creation_flow.validate_name"),
            patch("gms_helpers.asset_creation_flow.validate_parent_path_for_project"),
            patch("gms_helpers.asset_creation_flow.update_yyp_file", return_value=False),
            patch("gms_helpers.asset_cli.create.SpriteAsset") as sprite_cls,
        ):
            sprite_cls.return_value.create_files.return_value = "sprites/spr_fail/spr_fail.yy"

            result, output = _capture_output(asset_helper.create_sprite, args)

        self.assertFalse(result)
        self.assertIn("Failed to update .yyp file for sprite 'spr_fail'", output)

    def test_create_wrapper_fails_only_for_maintenance_issues_it_introduced(self):
        already_missing = ("scr_gone", "scripts/scr_gone/scr_gone.yy")
        for post_missing, expected in (
            ([already_missing], True),
            ([already_missing, ("o_x", "objects/o_x/o_x.yy")], False),
        ):
            with self.subTest(post_missing=post_missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                create_synthetic_project(root, project_name="demo", ide_version="2026.1.1.34")
                args = _create_args("o_guard", parent_path="", project_root=str(root))
                with (
                    patch(
                        "gms_helpers.asset_creation_flow.run_auto_maintenance",
                        side_effect=[_maintenance_result([already_missing]), _maintenance_result(post_missing)],
                    ),
                    patch("gms_helpers.asset_creation_flow.handle_maintenance_failure", return_value=False) as failure,
                ):
                    result, output = _capture_output(asset_helper.create_object, args)

                self.assertIs(result, expected)
                self.assertIn("they do not block this change", output)
                self.assertTrue((root / "objects/o_guard/o_guard.yy").exists())
                self.assertEqual(failure.called, not expected)


class TestCreateThroughCli(unittest.TestCase):
    """`gms asset create` accepts the forms agents send and is not blocked by older project problems."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        create_synthetic_project(self.root, project_name="demo", ide_version="2026.1.1.34")

    def tearDown(self):
        self._temp.cleanup()

    def _gms(self, *argv: str) -> tuple[bool, str]:
        from gms_helpers import gms

        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["gms", "--project-root", str(self.root), "asset", "create", *argv]),
            patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}),
            redirect_stdout(output),
        ):
            try:
                ok = gms.main()
            except (GMSError, SystemExit):
                ok = False
        return bool(ok), output.getvalue()

    def _folder_paths(self) -> set[str]:
        project = json.loads((self.root / "demo.yyp").read_text(encoding="utf-8"))
        return {folder["folderPath"] for folder in project["Folders"]}

    def test_folder_needs_only_a_name_and_takes_a_windows_parent_path(self):
        self.assertTrue(self._gms("folder", "World")[0])
        self.assertTrue(self._gms("folder", "Levels", "--parent-path", "folders\\World.yy")[0])
        self.assertLessEqual({"folders/World.yy", "folders/World/Levels.yy"}, self._folder_paths())

        ok, output = self._gms("room", "rm_level1", "--parent-path", "folders\\World\\Levels.yy")
        self.assertTrue(ok, output)
        self.assertTrue((self.root / "rooms/rm_level1/rm_level1.yy").exists())

    def test_obj_prefixed_object_is_accepted(self):
        ok, output = self._gms("object", "obj_player")
        self.assertTrue(ok, output)
        self.assertTrue((self.root / "objects/obj_player/obj_player.yy").exists())

    def test_a_missing_asset_the_project_already_had_does_not_block_creation(self):
        self.assertTrue(self._gms("script", "scr_gone")[0])
        (self.root / "scripts/scr_gone/scr_gone.yy").unlink()

        ok, output = self._gms("script", "scr_three")

        self.assertTrue(ok, output)
        self.assertIn("they do not block this change", output)
        self.assertTrue((self.root / "scripts/scr_three/scr_three.yy").exists())


class TestDeleteAndMain(unittest.TestCase):
    def _delete_args(self, asset_type, name, *, dry_run=False):
        return SimpleNamespace(
            asset_type=asset_type,
            name=name,
            dry_run=dry_run,
            skip_maintenance=False,
            no_auto_fix=False,
            maintenance_verbose=True,
        )

    def _run_delete(self, root, args, maintenance_results=2):
        old_cwd = Path.cwd()
        os.chdir(root)
        try:
            with (
                patch(
                    "gms_helpers.asset_cli.delete.run_auto_maintenance",
                    side_effect=[_maintenance_result() for _ in range(maintenance_results)],
                ) as maintenance,
                patch("gms_helpers.asset_cli.delete.validate_asset_creation_safe", return_value=True),
            ):
                result, output = _capture_output(asset_helper.delete_asset, args)
        finally:
            os.chdir(old_cwd)
        return result, output, maintenance

    def test_delete_asset_dry_run_lists_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            asset_dir = root / "scripts" / "scr_demo"
            asset_dir.mkdir(parents=True)
            (asset_dir / "scr_demo.yy").write_text("{}", encoding="utf-8")
            (asset_dir / "scr_demo.gml").write_text("// test", encoding="utf-8")
            project_data = {"resources": [{"id": {"name": "scr_demo", "path": "scripts/scr_demo/scr_demo.yy"}}]}
            (root / "demo.yyp").write_text(json.dumps(project_data), encoding="utf-8")

            result, output, maintenance = self._run_delete(
                root, self._delete_args("script", "scr_demo", dry_run=True), maintenance_results=1
            )
            self.assertEqual(maintenance.call_args.kwargs["fix_issues"], False)
            self.assertTrue(asset_dir.exists())

        self.assertTrue(result)
        self.assertIn("[DRY-RUN] Would delete asset 'scr_demo' (script)", output)
        self.assertIn("scripts/scr_demo", output)

    def test_delete_asset_updates_project_and_runs_report_only_maintenance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            # IDE-style exact-case folder; the path comes from the registration, not the name.
            asset_dir = root / "objects" / "O_Enemy"
            asset_dir.mkdir(parents=True)
            (asset_dir / "O_Enemy.yy").write_text("{}", encoding="utf-8")
            (asset_dir / "Create_0.gml").write_text("// create", encoding="utf-8")
            project_data = {"resources": [{"id": {"name": "O_Enemy", "path": "objects/O_Enemy/O_Enemy.yy"}}]}
            (root / "demo.yyp").write_text(json.dumps(project_data), encoding="utf-8")

            result, output, maintenance = self._run_delete(root, self._delete_args("object", "O_Enemy"))
            saved = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))
            self.assertFalse(asset_dir.exists())

        self.assertTrue(result)
        self.assertIn("Asset 'O_Enemy' deleted successfully", output)
        self.assertEqual(saved["resources"], [])
        self.assertEqual(maintenance.call_count, 2)
        self.assertTrue(all(call.kwargs["fix_issues"] is False for call in maintenance.call_args_list))

    def test_delete_asset_requires_matching_type(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            asset_dir = root / "objects" / "o_player"
            asset_dir.mkdir(parents=True)
            (asset_dir / "o_player.yy").write_text("{}", encoding="utf-8")
            project_data = {"resources": [{"id": {"name": "o_player", "path": "objects/o_player/o_player.yy"}}]}
            (root / "demo.yyp").write_text(json.dumps(project_data), encoding="utf-8")

            result, output, _ = self._run_delete(root, self._delete_args("script", "o_player"), maintenance_results=1)
            saved = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))
            self.assertTrue(asset_dir.exists())

        self.assertFalse(result)
        self.assertIn("is not a script", output)
        self.assertEqual(saved["resources"], project_data["resources"])

    def test_delete_room_removes_room_order_entry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            asset_dir = root / "rooms" / "r_old"
            asset_dir.mkdir(parents=True)
            (asset_dir / "r_old.yy").write_text("{}", encoding="utf-8")
            project_data = {
                "resources": [{"id": {"name": "r_old", "path": "rooms/r_old/r_old.yy"}}],
                "RoomOrderNodes": [{"roomId": {"name": "r_old", "path": "rooms/r_old/r_old.yy"}}],
            }
            (root / "demo.yyp").write_text(json.dumps(project_data), encoding="utf-8")

            result, _output, _ = self._run_delete(root, self._delete_args("room", "r_old"))
            saved = json.loads((root / "demo.yyp").read_text(encoding="utf-8"))

        self.assertTrue(result)
        self.assertEqual(saved["RoomOrderNodes"], [])

    def test_delete_asset_rejects_unknown_type(self):
        args = SimpleNamespace(
            asset_type="bogus",
            name="whatever",
            dry_run=False,
            skip_maintenance=True,
            no_auto_fix=False,
            maintenance_verbose=True,
        )
        result, output = _capture_output(asset_helper.delete_asset, args)
        self.assertFalse(result)
        self.assertIn("Unsupported asset type", output)

    def test_delete_asset_rejects_path_traversal_name(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            victim = root / "victim"
            project.mkdir()
            victim.mkdir()
            args = SimpleNamespace(
                asset_type="script",
                name="../../victim",
                dry_run=False,
                skip_maintenance=True,
                no_auto_fix=False,
                maintenance_verbose=True,
            )

            old_cwd = Path.cwd()
            os.chdir(project)
            try:
                result, output = _capture_output(asset_helper.delete_asset, args)
            finally:
                os.chdir(old_cwd)

            self.assertFalse(result)
            self.assertIn("Invalid asset name", output)
            self.assertTrue(victim.exists())

    def test_main_builds_parser_and_routes_command(self):
        with (
            patch.object(sys, "argv", ["asset_helper", "maint", "lint"]),
            patch("gms_helpers.asset_cli.parser.validate_working_directory"),
            patch("gms_helpers.asset_cli.parser.maint_lint_command", return_value=True) as maint_lint,
        ):
            result = asset_helper.main()

        self.assertTrue(result)
        maint_lint.assert_called_once()

    def test_main_propagates_gms_error_and_handles_interrupt_and_unexpected(self):
        error = GMSError("broken")
        with (
            patch.object(sys, "argv", ["asset_helper", "maint", "lint"]),
            patch("gms_helpers.asset_cli.parser.validate_working_directory"),
            patch("gms_helpers.asset_cli.parser.maint_lint_command", side_effect=error),
        ):
            with self.assertRaises(GMSError):
                asset_helper.main()

        with (
            patch.object(sys, "argv", ["asset_helper", "maint", "lint"]),
            patch("gms_helpers.asset_cli.parser.validate_working_directory"),
            patch("gms_helpers.asset_cli.parser.maint_lint_command", side_effect=KeyboardInterrupt),
        ):
            result, output = _capture_output(asset_helper.main)
            self.assertFalse(result)
            self.assertIn("Operation cancelled.", output)

        with (
            patch.object(sys, "argv", ["asset_helper", "maint", "lint"]),
            patch("gms_helpers.asset_cli.parser.validate_working_directory"),
            patch("gms_helpers.asset_cli.parser.maint_lint_command", side_effect=RuntimeError("boom")),
        ):
            result, output = _capture_output(asset_helper.main)
            self.assertFalse(result)
            self.assertIn("Unexpected error: boom", output)


class TestMaintenanceCommands(unittest.TestCase):
    def test_basic_maintenance_commands(self):
        with (
            patch("gms_helpers.asset_cli.maintenance.lint_project", return_value=[SimpleNamespace(severity="warning")]),
            patch("gms_helpers.asset_cli.maintenance.print_lint_report"),
        ):
            result, output = _capture_output(asset_helper.maint_lint_command, SimpleNamespace(fix=False))
        self.assertTrue(result)
        self.assertIn("Scanning project for issues", output)

        with (
            patch(
                "gms_helpers.maintenance.tidy_json.validate_project_json",
                return_value=[("a.yy", True), ("b.yy", False)],
            ),
            patch("gms_helpers.maintenance.tidy_json.print_json_validation_report"),
        ):
            result, output = _capture_output(asset_helper.maint_validate_json_command, SimpleNamespace())
        self.assertFalse(result)
        self.assertIn("Validating JSON syntax", output)

        with (
            patch("gms_helpers.asset_cli.maintenance.find_orphaned_assets", return_value=[("obj", "object")]),
            patch("gms_helpers.asset_cli.maintenance.find_missing_assets", return_value=["missing.yy"]),
            patch("gms_helpers.asset_cli.maintenance.print_orphan_report"),
        ):
            result, output = _capture_output(asset_helper.maint_list_orphans_command, SimpleNamespace())
        self.assertTrue(result)
        self.assertIn("orphaned and missing assets", output)

        with (
            patch("gms_helpers.asset_cli.maintenance.prune_missing_assets", return_value=["ghost.yy"]),
            patch("gms_helpers.asset_cli.maintenance.print_prune_report"),
        ):
            result, output = _capture_output(
                asset_helper.maint_prune_missing_command,
                SimpleNamespace(dry_run=True),
            )
        self.assertTrue(result)
        self.assertIn("Scanning for missing asset references", output)

        issues = [SimpleNamespace(severity="error"), SimpleNamespace(severity="warning")]
        with (
            patch("gms_helpers.asset_cli.maintenance.validate_folder_paths", return_value=issues),
            patch("gms_helpers.asset_cli.maintenance.print_path_validation_report"),
        ):
            result, output = _capture_output(
                asset_helper.maint_validate_paths_command,
                SimpleNamespace(strict_disk_check=True, include_parent_folders=True),
            )
        self.assertFalse(result)
        self.assertIn("including parent folders", output)

    def test_dedupe_resources_and_fix_issues(self):
        args = SimpleNamespace(dry_run=True, auto=False)
        project_data = {"resources": []}
        with (
            patch("gms_helpers.utils.find_yyp_file", return_value="demo.yyp"),
            patch("gms_helpers.utils.load_json", return_value=project_data),
            patch(
                "gms_helpers.utils.dedupe_resources",
                return_value=(project_data, 2, ["dup 1", "dup 2"]),
            ),
            patch("gms_helpers.utils.save_json") as save_json,
        ):
            result, output = _capture_output(asset_helper.maint_dedupe_resources_command, args)
        self.assertTrue(result)
        self.assertIn("Would remove 2 duplicate resource entries", output)
        save_json.assert_not_called()

        with patch("gms_helpers.asset_cli.maintenance.run_auto_maintenance") as run_maintenance:
            run_maintenance.return_value = SimpleNamespace(has_errors=False)
            result, output = _capture_output(asset_helper.maint_fix_issues_command, SimpleNamespace(verbose=True))
        self.assertTrue(result)
        self.assertIn("Auto-maintenance completed successfully", output)
        run_maintenance.assert_called_once_with(".", fix_issues=True, verbose=True)

    def test_sync_events_command_handles_specific_and_all_objects(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            object_yy = root / "objects" / "O_Player" / "o_player.yy"
            object_yy.parent.mkdir(parents=True)
            object_yy.write_text("{}", encoding="utf-8")
            with (
                patch(
                    "gms_helpers.project_validation.resolve_asset_reference",
                    return_value={"name": "o_player", "path": "objects/O_Player/o_player.yy"},
                ),
                patch(
                    "gms_helpers.maintenance.event_sync.sync_object_events",
                    return_value={"orphaned_found": 1, "orphaned_fixed": 1, "missing_found": 1, "missing_created": 1},
                ) as sync_object,
            ):
                result, output = _capture_output(
                    asset_helper.maint_sync_events_command,
                    SimpleNamespace(fix=True, object="o_player", project_root=str(root)),
                )
            self.assertEqual(Path(sync_object.call_args.args[0]), object_yy.resolve())
        self.assertTrue(result)
        self.assertIn("o_player", output)
        self.assertIn("CREATED", output)

        with patch(
            "gms_helpers.project_validation.resolve_asset_reference",
            side_effect=AssetNotFoundError("Reference 'o_missing' is not a registered object"),
        ):
            result, output = _capture_output(
                asset_helper.maint_sync_events_command,
                SimpleNamespace(fix=False, object="o_missing"),
            )
        self.assertFalse(result)
        self.assertIn("not found", output)

        with patch(
            "gms_helpers.maintenance.event_sync.sync_all_object_events",
            return_value={
                "objects_processed": 4,
                "orphaned_found": 0,
                "orphaned_fixed": 0,
                "missing_found": 0,
                "missing_created": 0,
            },
        ):
            result, output = _capture_output(
                asset_helper.maint_sync_events_command,
                SimpleNamespace(fix=False, object=None),
            )
        self.assertTrue(result)
        self.assertIn("All object events are properly synchronized", output)

    def test_clean_old_files_and_clean_orphans(self):
        with patch("gms_helpers.maintenance.clean_unused_assets.clean_old_yy_files", return_value=(3, 0)):
            result, output = _capture_output(
                asset_helper.maint_clean_old_files_command,
                SimpleNamespace(delete=False),
            )
        self.assertTrue(result)
        self.assertIn("Found 3 .old.yy files", output)

        cleanup_result = {
            "total_deleted": 25,
            "deleted_directories": ["objects/old"],
            "errors": ["failed one", "failed two"],
            "deleted_files": [f"file_{i}.yy" for i in range(25)],
        }
        with patch("gms_helpers.asset_cli.maintenance.delete_orphan_files", return_value=cleanup_result):
            result, output = _capture_output(
                asset_helper.maint_clean_orphans_command,
                SimpleNamespace(delete=False, skip_types=["folder"]),
            )
        self.assertFalse(result)
        self.assertIn("Found 25 orphaned files to remove", output)
        self.assertIn("and 5 more files", output)
        self.assertIn("2 errors occurred", output)

        cleanup_result_delete = {
            "total_deleted": 3,
            "deleted_directories": ["objects/a", "sprites/b"],
            "errors": [],
            "deleted_files": [],
        }
        with patch("gms_helpers.asset_cli.maintenance.delete_orphan_files", return_value=cleanup_result_delete):
            result, output = _capture_output(
                asset_helper.maint_clean_orphans_command,
                SimpleNamespace(delete=True, skip_types=[]),
            )
        self.assertTrue(result)
        self.assertIn("Removed 2 empty directories", output)

    def test_audit_purge_folder_and_list_commands(self):
        analysis_results = {
            "phase_1_results": {"referenced_files_count": 10},
            "phase_2_results": {
                "filesystem_files_count": 14,
                "derivable_orphans": ["a.yy", "b.yy"],
                "string_references": {
                    "by_type": {"sprite": ["spr_player"]},
                    "cross_reference": {
                        "string_refs_found_exact": ["spr_player"],
                        "string_refs_found_case_diff": [],
                        "string_refs_missing": ["spr_missing"],
                    },
                },
            },
            "final_analysis": {
                "missing_but_referenced_count": 1,
                "true_orphans_count": 2,
                "case_sensitivity_issues_count": 1,
                "missing_but_referenced": ["missing.yy"],
                "true_orphans": ["orphan_1.yy", "orphan_2.yy"],
                "case_sensitivity_issues": ["Sprite.yy vs sprite.yy"],
            },
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "audit.json"
            with patch("gms_helpers.maintenance.audit.comprehensive_analysis", return_value=analysis_results):
                result, output = _capture_output(
                    asset_helper.maint_audit_command,
                    SimpleNamespace(output=str(output_file)),
                )
            self.assertTrue(result)
            self.assertIn("[OK] Audit complete", output)
            self.assertNotIn("Phase", output)
            saved = json.loads(output_file.read_text(encoding="utf-8"))
            self.assertNotIn("phase", saved)
            self.assertNotIn("status", saved)
            self.assertEqual(saved["counts"]["truly_orphan"], 2)

        with (
            patch(
                "gms_helpers.asset_cli.maintenance.find_orphaned_assets",
                return_value=[("objects/o_ghost/o_ghost.yy", "object")],
            ),
            patch("gms_helpers.asset_cli.maintenance.get_keep_patterns", return_value=[]),
            patch(
                "gms_helpers.asset_cli.maintenance.move_to_trash",
                return_value={
                    "errors": ["warn"],
                    "moved_count": 1,
                    "trash_folder": "/tmp/project/.maintenance_trash/trash_1",
                },
            ),
        ):
            result, output = _capture_output(
                asset_helper.maint_purge_command,
                SimpleNamespace(apply=True, keep=[], project_root="/tmp/project"),
            )
        # A move error is a failed purge, not a success.
        self.assertFalse(result)
        self.assertIn("[PACKAGE] MOVE MODE: Moving files to trash folder...", output)
        self.assertNotIn("delet", output.lower())
        self.assertIn("[ERROR] warn", output)

        with patch(
            "gms_helpers.asset_cli.maintenance.remove_folder_from_yyp", return_value=(True, "Removed folder", [])
        ):
            result, output = _capture_output(
                asset_helper.remove_folder_command,
                SimpleNamespace(folder_path="folders/Test.yy", force=False, dry_run=True),
            )
        self.assertTrue(result)
        self.assertIn("DRY RUN", output)

        folders = [{"name": "Audio", "path": "folders/Audio.yy"}, {"name": "Sprites", "path": "folders/Sprites.yy"}]
        with patch(
            "gms_helpers.asset_cli.maintenance.list_folders_in_yyp", return_value=(True, folders, "2 folders found")
        ):
            result, output = _capture_output(
                asset_helper.list_folders_command,
                SimpleNamespace(show_paths=True),
            )
        self.assertTrue(result)
        self.assertIn("Audio -> folders/Audio.yy", output)

        with patch("gms_helpers.asset_cli.maintenance.list_folders_in_yyp", return_value=(False, [], "bad project")):
            result, output = _capture_output(
                asset_helper.list_folders_command,
                SimpleNamespace(show_paths=False),
            )
        self.assertFalse(result)
        self.assertIn("[ERROR] bad project", output)

    def test_purge_no_orphans_and_no_placeholder_commands(self):
        self.assertFalse(hasattr(asset_helper, "maint_test_command"))

        with (
            patch("gms_helpers.asset_cli.maintenance.find_orphaned_assets", return_value=[]),
        ):
            result, output = _capture_output(
                asset_helper.maint_purge_command,
                SimpleNamespace(apply=False, keep=[], project_root="/tmp/project"),
            )
        self.assertTrue(result)
        self.assertIn("No orphaned assets found to purge", output)


if __name__ == "__main__":
    unittest.main()
