"""Regression tests for asset-slice map fixes: ASSET-01/FIRST-11, PROJE-07, SHARF-02, CLI-06, CLI-13, CLI-05."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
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
from gms_helpers.path_safety import assert_project_tree_contained, find_project_tree_violation, project_child_path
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

    def test_rename_and_duplicate_refuse_gml_keywords_and_builtins_without_writing(self):
        before = self._snapshot()
        reserved_names = ["if", "self", "x", "draw_text", "true", "c_white"]
        for new_name in reserved_names:
            for handler, asset_path in (
                (handle_workflow_rename, "objects/o_enemy/o_enemy.yy"),
                (handle_workflow_duplicate, "scripts/scr_spawn/scr_spawn.yy"),
            ):
                with self.subTest(handler=handler.__name__, new_name=new_name):
                    args = SimpleNamespace(
                        project_root=str(self.project), asset_path=asset_path, new_name=new_name, yes=True
                    )
                    with self.assertRaises(InvalidAssetTypeError) as ctx:
                        handler(args)
                    self.assertIn("cannot be used as an asset name", str(ctx.exception))
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self.spawn.read_text(encoding="utf-8"), self.SPAWN_GML)

    def test_cli_rename_to_gml_keyword_exits_with_error(self):
        for bad_name in ("if", "self", "x", "draw_text"):
            with self.subTest(bad_name=bad_name):
                ok, payload = _run_gms_json(
                    ["--project-root", str(self.project), "workflow", "rename", "objects/o_enemy/o_enemy.yy", bad_name]
                )
                self.assertFalse(ok)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["exit_code"], InvalidAssetTypeError.exit_code)
                self.assertEqual(self.spawn.read_text(encoding="utf-8"), self.SPAWN_GML)

    def test_rename_preflight_refuses_gml_keywords_and_builtins(self):
        for bad_name in ("if", "self", "x", "draw_text"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValidationError):
                    preflight_asset_rename(
                        self.project,
                        "o_enemy",
                        bad_name,
                        "object",
                        old_path="objects/o_enemy/o_enemy.yy",
                        new_path=f"objects/{bad_name}/{bad_name}.yy",
                    )


class TestHardLinksInVcsMetadata(unittest.TestCase):
    """code SHARF-02: a project at the root of a plain local git clone passes path safety."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.outside = self.base / "outside.txt"
        self.outside.write_text("outside", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_local_clone_with_hard_linked_objects_is_contained_and_mutable(self):
        source = _write_project(self.base / "source")
        (source / "rooms" / ".keep").write_text("", encoding="utf-8")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q"], cwd=source, check=True)
        subprocess.run([*git, "add", "-A"], cwd=source, check=True)
        subprocess.run([*git, "commit", "-qm", "init"], cwd=source, check=True)
        subprocess.run(["git", "clone", "-q", str(source), str(self.base / "clone")], check=True)
        clone = self.base / "clone"
        linked = [p for p in (clone / ".git" / "objects").rglob("*") if p.is_file() and p.stat().st_nlink > 1]
        if not linked:
            self.skipTest("this filesystem did not hard-link the clone's objects")

        self.assertIsNone(find_project_tree_violation(clone))
        ok, payload = _run_gms_json(["--project-root", str(clone), "asset", "create", "script", "scr_cloned"])
        self.assertTrue(ok, payload)
        self.assertTrue((clone / "scripts" / "scr_cloned" / "scr_cloned.yy").is_file())

    def test_hard_link_outside_root_vcs_metadata_is_still_refused(self):
        project = _write_project(self.base / "game")
        for relative in ("rooms/linked.txt", "objects/.git/linked.txt"):
            with self.subTest(relative=relative):
                target = project / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(self.outside, target)
                found = find_project_tree_violation(project)
                self.assertIsNotNone(found)
                self.assertEqual((found.kind, found.relative_path), ("multiply_linked", relative))
                target.unlink()

    def test_hard_link_in_root_vcs_metadata_is_allowed(self):
        project = _write_project(self.base / "game")
        for name in (".git", ".hg", ".svn"):
            (project / name / "objects").mkdir(parents=True)
            os.link(self.outside, project / name / "objects" / "pack")
        self.assertEqual(assert_project_tree_contained(project), project.resolve())

    def test_escaping_symlink_in_vcs_metadata_is_still_refused(self):
        project = _write_project(self.base / "game")
        (project / ".git").mkdir()
        (project / ".git" / "hooks").symlink_to(self.base)
        found = find_project_tree_violation(project)
        self.assertIsNotNone(found)
        self.assertEqual((found.kind, found.relative_path), ("escaping_link", ".git/hooks"))

    def test_tool_paths_cannot_reach_vcs_metadata(self):
        project = _write_project(self.base / "game")
        for parts in ((".git", "objects", "pack"), (".GIT/config",), ("scripts", "..", ".hg", "store")):
            with self.subTest(parts=parts):
                with self.assertRaises(ValidationError):
                    project_child_path(*parts, project_root=project)
        self.assertEqual(project_child_path("objects", ".git", project_root=project), project / "objects" / ".git")


class TestDryRunDeleteEnvelope(unittest.TestCase):
    """agent CLI-06: a --json dry-run delete says it is a preview and lists what would change."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = _write_project(Path(self._tmp.name) / "game")
        rel_path = ObjectAsset().create_files(self.project, "o_coin", "")
        yyp = load_json_loose(self.project / "Fresh.yyp")
        yyp["resources"].append({"id": {"name": "o_coin", "path": rel_path}})
        (self.project / "Fresh.yyp").write_text(json.dumps(yyp), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _delete(self, *extra: str) -> tuple[bool, dict]:
        return _run_gms_json(["--project-root", str(self.project), "asset", "delete", "object", "o_coin", *extra])

    def test_dry_run_envelope_is_a_preview(self):
        yyp_before = (self.project / "Fresh.yyp").read_bytes()
        ok, payload = self._delete("--dry-run")
        self.assertTrue(ok)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["data"]["dry_run"])
        self.assertEqual(
            payload["data"]["would_change"],
            ["Fresh.yyp", "objects/o_coin/Create_0.gml", "objects/o_coin/o_coin.yy"],
        )
        self.assertTrue(payload["message"].startswith("Would delete object 'o_coin'"), payload["message"])
        self.assertNotIn("completed successfully", payload["message"])
        self.assertEqual((self.project / "Fresh.yyp").read_bytes(), yyp_before)
        self.assertTrue((self.project / "objects" / "o_coin" / "o_coin.yy").is_file())

    def test_real_delete_envelope_says_it_deleted(self):
        ok, payload = self._delete()
        self.assertTrue(ok, payload)
        self.assertFalse(payload["data"]["dry_run"])
        self.assertEqual(payload["message"], "Deleted object 'o_coin'")
        self.assertFalse((self.project / "objects" / "o_coin").exists())


class TestMaintenanceCommandsTellTheTruth(unittest.TestCase):
    """content CLI-05: no placeholder maintenance command and no purge flag that does nothing."""

    def _asset_helper(self, *argv: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            project = _write_project(Path(tmp) / "game")
            env = {**os.environ, "GMS_MCP_TELEMETRY": "off", "PYTHONPATH": str(SRC_ROOT)}
            return subprocess.run(
                [sys.executable, "-m", "gms_helpers.asset_helper", *argv],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_maint_test_placeholder_is_gone(self):
        completed = self._asset_helper("maint", "test")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("invalid choice: 'test'", completed.stderr)
        self.assertNotIn("subsequent steps", completed.stdout)

    def test_purge_has_no_delete_flag(self):
        completed = self._asset_helper("maint", "purge", "--apply", "--delete")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("unrecognized arguments: --delete", completed.stderr)


if __name__ == "__main__":
    unittest.main()
