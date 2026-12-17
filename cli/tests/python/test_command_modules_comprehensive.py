#!/usr/bin/env python3
"""Behavior tests for CLI command handler modules on real temporary projects."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers.assets import ObjectAsset, RoomAsset, ScriptAsset
from gms_helpers.commands.asset_commands import handle_asset_create
from gms_helpers.commands.event_commands import handle_event_add, handle_event_list
from gms_helpers.commands.maintenance_commands import (
    handle_maintenance_normalize_names,
    handle_maintenance_validate_json,
)
from gms_helpers.commands.room_commands import handle_room_instance_list, handle_room_layer_add
from gms_helpers.commands.workflow_commands import handle_workflow_duplicate, handle_workflow_safe_delete
from gms_helpers.utils import load_json_loose


def _create_project(root: Path) -> Path:
    for folder in ("objects", "sprites", "scripts", "rooms", "folders"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    yyp_data = {
        "$GMProject": "v1",
        "%Name": "TestProject",
        "name": "TestProject",
        "Folders": [
            {
                "$GMFolder": "",
                "%Name": "Scripts",
                "folderPath": "folders/Scripts.yy",
                "name": "Scripts",
                "resourceType": "GMFolder",
                "resourceVersion": "2.0",
            },
            {
                "$GMFolder": "",
                "%Name": "Objects",
                "folderPath": "folders/Objects.yy",
                "name": "Objects",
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
        "resources": [],
        "RoomOrderNodes": [],
        "resourceType": "GMProject",
        "resourceVersion": "2.0",
    }
    (root / "TestProject.yyp").write_text(json.dumps(yyp_data, indent=2), encoding="utf-8")
    return root


class _ProjectTestCase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.project_root = _create_project(Path(self._temp.name))
        self._old_cwd = Path.cwd()
        os.chdir(self.project_root)

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._temp.cleanup()

    def _register_resource(self, name: str, rel_path: str) -> None:
        yyp_path = self.project_root / "TestProject.yyp"
        data = load_json_loose(yyp_path)
        assert data is not None
        data["resources"].append({"id": {"name": name, "path": rel_path}})
        yyp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class TestAssetCommands(_ProjectTestCase):
    """Test asset command handlers against a real project."""

    def test_handle_asset_create_script(self):
        args = SimpleNamespace(
            asset_type="script",
            name="scr_demo",
            parent_path="folders/Scripts.yy",
            constructor=False,
            code="function scr_demo() { return 1; }\n",
            skip_maintenance=True,
            no_auto_fix=True,
            maintenance_verbose=False,
            project_root=str(self.project_root),
        )

        result = handle_asset_create(args)

        self.assertTrue(result)
        self.assertTrue((self.project_root / "scripts" / "scr_demo" / "scr_demo.yy").is_file())
        self.assertIn("scr_demo", (self.project_root / "scripts" / "scr_demo" / "scr_demo.gml").read_text("utf-8"))
        project = load_json_loose(self.project_root / "TestProject.yyp")
        assert project is not None
        self.assertIn("scr_demo", [entry["id"]["name"] for entry in project["resources"]])


class TestEventCommands(_ProjectTestCase):
    """Test event command handlers against a real object asset."""

    def setUp(self):
        super().setUp()
        rel = ObjectAsset().create_files(self.project_root, "o_player", "folders/Objects.yy")
        self._register_resource("o_player", rel)

    def test_handle_event_add_and_list(self):
        add_result = handle_event_add(SimpleNamespace(object="o_player", event="create", template="hp = 10;\n"))
        self.assertTrue(add_result)
        gml_path = self.project_root / "objects" / "o_player" / "Create_0.gml"
        self.assertTrue(gml_path.is_file())
        self.assertIn("hp = 10;", gml_path.read_text(encoding="utf-8"))

        list_result = handle_event_list(SimpleNamespace(object="o_player"))
        self.assertTrue(list_result.success)
        self.assertEqual(list_result.data["count"], 1)
        self.assertEqual(list_result.data["events"][0]["filename"], "Create_0.gml")


class TestWorkflowCommands(_ProjectTestCase):
    """Test workflow command handlers against real project assets."""

    def setUp(self):
        super().setUp()
        rel = ScriptAsset().create_files(self.project_root, "scr_origin", "folders/Scripts.yy")
        self._register_resource("scr_origin", rel)

    def test_handle_workflow_duplicate(self):
        args = SimpleNamespace(
            project_root=str(self.project_root),
            asset_path="scripts/scr_origin/scr_origin.yy",
            new_name="scr_copy",
            yes=True,
        )
        with patch("gms_helpers.commands.workflow_commands.should_compile_verify_after_mutation", return_value=False):
            result = handle_workflow_duplicate(args)

        self.assertTrue(result.success)
        self.assertTrue((self.project_root / "scripts" / "scr_copy" / "scr_copy.yy").is_file())
        project = load_json_loose(self.project_root / "TestProject.yyp")
        assert project is not None
        names = [entry["id"]["name"] for entry in project["resources"]]
        self.assertIn("scr_origin", names)
        self.assertIn("scr_copy", names)

    def test_handle_workflow_safe_delete(self):
        args = SimpleNamespace(
            project_root=str(self.project_root),
            asset_type="script",
            asset_name="scr_origin",
            force=False,
            apply=True,
        )
        with patch("gms_helpers.commands.workflow_commands.should_compile_verify_after_mutation", return_value=False):
            result = handle_workflow_safe_delete(args)

        self.assertTrue(result.success)
        self.assertFalse((self.project_root / "scripts" / "scr_origin").exists())
        project = load_json_loose(self.project_root / "TestProject.yyp")
        assert project is not None
        self.assertEqual(project["resources"], [])


class TestRoomCommands(_ProjectTestCase):
    """Test room command handlers against a real room asset."""

    def setUp(self):
        super().setUp()
        rel = RoomAsset().create_files(self.project_root, "r_test", "folders/Rooms.yy")
        self._register_resource("r_test", rel)

    def test_handle_room_layer_add_and_instance_list(self):
        add_result = handle_room_layer_add(
            SimpleNamespace(
                room_name="r_test",
                layer_name="Instances_New",
                layer_type="instance",
                depth=100,
                tileset=None,
            )
        )
        self.assertTrue(add_result.success)
        room_data = load_json_loose(self.project_root / "rooms" / "r_test" / "r_test.yy")
        assert room_data is not None
        layer_names = [layer["name"] for layer in room_data["layers"]]
        self.assertIn("Instances_New", layer_names)

        list_result = handle_room_instance_list(SimpleNamespace(room_name="r_test", layer=None))
        self.assertTrue(list_result.success)
        self.assertEqual(list_result.data["room_name"], "r_test")
        self.assertEqual(list_result.data["instances"], [])


class TestMaintenanceCommands(_ProjectTestCase):
    """Test maintenance command handlers against a real project."""

    def test_handle_maintenance_normalize_names(self):
        rel = RoomAsset().create_files(self.project_root, "bad_room", "folders/Rooms.yy")
        self._register_resource("bad_room", rel)

        result = handle_maintenance_normalize_names(
            SimpleNamespace(project_root=str(self.project_root), fix=False, asset_type="room")
        )

        self.assertTrue(result.success)
        self.assertTrue(result.data["dry_run"])
        planned = result.data["planned"]
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]["asset_name"], "bad_room")
        self.assertEqual(planned[0]["target_name"], "r_bad_room")
        self.assertTrue((self.project_root / "rooms" / "bad_room" / "bad_room.yy").is_file())

    def test_handle_maintenance_validate_json_reports_invalid_files(self):
        (self.project_root / "broken.yy").write_text("{not valid json", encoding="utf-8")

        result = handle_maintenance_validate_json(SimpleNamespace())

        self.assertFalse(result.success)
        self.assertGreaterEqual(result.issues_found, 1)


if __name__ == "__main__":
    unittest.main()
