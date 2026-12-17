"""Regression tests for asset-slice map fixes: ASSET-01/FIRST-11, PROJE-07, SHARF-02, CLI-06, CLI-13, CLI-05."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import gms
from gms_helpers.assets import NoteAsset, ObjectAsset, ScriptAsset
from gms_helpers.commands.workflow_commands import handle_workflow_duplicate, handle_workflow_rename
from gms_helpers.exceptions import GMSError, InvalidAssetTypeError, ValidationError
from gms_helpers.reference_scanner import preflight_asset_rename
from gms_helpers.utils import load_json_loose, validate_parent_path_for_project


def _write_project(root: Path, folders: list[str] | None = None) -> Path:
    """Write a GameMaker project shaped like a fresh IDE project (rooms only)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "rooms").mkdir(exist_ok=True)
    yyp = {
        "$GMProject": "v1",
        "%Name": "Fresh",
        "name": "Fresh",
        "resources": [],
        "Folders": [
            {
                "$GMFolder": "",
                "%Name": Path(path).stem,
                "folderPath": path,
                "name": Path(path).stem,
                "resourceType": "GMFolder",
                "resourceVersion": "2.0",
            }
            for path in (folders or [])
        ],
        "resourceType": "GMProject",
        "resourceVersion": "2.0",
    }
    (root / "Fresh.yyp").write_text(json.dumps(yyp, indent=2), encoding="utf-8")
    return root


def _run_gms_json(argv: list[str]) -> tuple[bool, dict]:
    stdout_buf = io.StringIO()
    with (
        patch.object(sys, "argv", ["gms", "--json", *argv]),
        patch.dict(os.environ, {"GMS_MCP_TELEMETRY": "off"}, clear=False),
        contextlib.redirect_stdout(stdout_buf),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        try:
            ok = gms.main()
        except GMSError:
            ok = False
    return ok, json.loads(stdout_buf.getvalue())


class TestReadmeCreateExample(unittest.TestCase):
    """ux ASSET-01 / flow FIRST-11: the quick-start create command works on a fresh project."""

    def _readme_create_command(self) -> list[str]:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        match = re.search(r"^gms --project-root \. (asset create script .+)$", readme, re.MULTILINE)
        self.assertIsNotNone(match, "README quick-start create example not found")
        return shlex.split(match.group(1))

    def test_readme_create_example_succeeds_on_project_without_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = _write_project(Path(tmp) / "game", folders=["folders/Rooms.yy"])
            ok, payload = _run_gms_json(["--project-root", str(project), *self._readme_create_command()])
            self.assertTrue(ok, payload)
            self.assertTrue(payload["ok"], payload)
            yyp = load_json_loose(project / "Fresh.yyp")
            self.assertIn("my_function", {res["id"]["name"] for res in yyp["resources"]})

    def test_missing_parent_path_error_says_to_leave_it_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = _write_project(Path(tmp) / "game", folders=["folders/Rooms.yy"])
            with self.assertRaises(ValidationError) as ctx:
                validate_parent_path_for_project(project, "folders/Scripts.yy")
            message = str(ctx.exception)
            self.assertIn("Leave the parent path out to use the default folder", message)
            self.assertIn("folders/Rooms.yy", message)

    def test_missing_parent_path_error_on_project_with_no_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = _write_project(Path(tmp) / "game")
            with self.assertRaises(ValidationError) as ctx:
                validate_parent_path_for_project(project, "folders/Scripts.yy")
            self.assertIn("the project has no folders yet", str(ctx.exception))
            self.assertNotIn("  - ", str(ctx.exception))


class TestRenameRefusesNonIdentifiers(unittest.TestCase):
    """code PROJE-07: rename and duplicate refuse names that are not GML identifiers before changing anything."""

    SPAWN_GML = "function scr_spawn() {\n    instance_create_depth(0, 0, 0, o_enemy);\n}\n"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = _write_project(Path(self._tmp.name) / "game")
        for asset, name in ((ObjectAsset(), "o_enemy"), (ScriptAsset(), "scr_spawn"), (NoteAsset(), "Readme")):
            rel_path = asset.create_files(self.project, name, "")
            yyp = load_json_loose(self.project / "Fresh.yyp")
            yyp["resources"].append({"id": {"name": name, "path": rel_path}})
            (self.project / "Fresh.yyp").write_text(json.dumps(yyp), encoding="utf-8")
        self.spawn = self.project / "scripts" / "scr_spawn" / "scr_spawn.gml"
        self.spawn.write_text(self.SPAWN_GML, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _snapshot(self) -> dict[str, bytes]:
        return {
            str(p.relative_to(self.project)): p.read_bytes()
            for p in self.project.rglob("*")
            if p.is_file() and ".gms_mcp" not in p.parts
        }

    def test_rename_and_duplicate_refuse_non_identifiers_without_writing(self):
        before = self._snapshot()
        cases = [
            (handle_workflow_rename, "objects/o_enemy/o_enemy.yy", "o-enemy"),
            (handle_workflow_rename, "objects/o_enemy/o_enemy.yy", "2enemy"),
            (handle_workflow_duplicate, "scripts/scr_spawn/scr_spawn.yy", "two words"),
        ]
        for handler, asset_path, new_name in cases:
            with self.subTest(new_name=new_name):
                args = SimpleNamespace(
                    project_root=str(self.project), asset_path=asset_path, new_name=new_name, yes=True
                )
                with self.assertRaises(InvalidAssetTypeError) as ctx:
                    handler(args)
                self.assertIn("Use letters, digits and underscores", str(ctx.exception))
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self.spawn.read_text(encoding="utf-8"), self.SPAWN_GML)

    def test_cli_rename_to_non_identifier_exits_with_error(self):
        ok, payload = _run_gms_json(
            ["--project-root", str(self.project), "workflow", "rename", "objects/o_enemy/o_enemy.yy", "o-enemy"]
        )
        self.assertFalse(ok)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], InvalidAssetTypeError.exit_code)
        self.assertEqual(self.spawn.read_text(encoding="utf-8"), self.SPAWN_GML)

    def test_identifier_rename_still_rewrites_code(self):
        result = handle_workflow_rename(
            SimpleNamespace(project_root=str(self.project), asset_path="objects/o_enemy/o_enemy.yy", new_name="o_foe")
        )
        self.assertTrue(result.success, result.message)
        self.assertIn("instance_create_depth(0, 0, 0, o_foe);", self.spawn.read_text(encoding="utf-8"))

    def test_notes_keep_free_names(self):
        result = handle_workflow_rename(
            SimpleNamespace(
                project_root=str(self.project), asset_path="notes/readme/Readme.yy", new_name="Design Notes"
            )
        )
        self.assertTrue(result.success, result.message)

    def test_rename_preflight_refuses_non_identifier(self):
        with self.assertRaises(ValidationError):
            preflight_asset_rename(
                self.project,
                "o_enemy",
                "o-enemy",
                "object",
                old_path="objects/o_enemy/o_enemy.yy",
                new_path="objects/o-enemy/o-enemy.yy",
            )


if __name__ == "__main__":
    unittest.main()
