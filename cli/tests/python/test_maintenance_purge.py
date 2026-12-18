import contextlib
import io
import unittest
import os
import shutil
import tempfile
import sys
from pathlib import Path

# Add src to path
PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gms_helpers.asset_helper import maint_purge_command
from gms_helpers.maintenance.orphan_cleanup import delete_orphan_files
from gms_helpers.maintenance.trash import move_to_trash, read_manifest, restore_from_trash
from gms_helpers.utils import save_pretty_json_gm


class TestMaintenancePurge(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.project_root = Path(self.test_dir)

        # Create a dummy .yyp file
        self.yyp_path = self.project_root / "test_project.yyp"
        self.yyp_data = {
            "resources": [{"id": {"name": "obj_referenced", "path": "objects/obj_referenced/obj_referenced.yy"}}]
        }
        save_pretty_json_gm(self.yyp_path, self.yyp_data)

        # Create directories
        (self.project_root / "objects" / "obj_referenced").mkdir(parents=True)
        (self.project_root / "objects" / "obj_orphaned").mkdir(parents=True)
        (self.project_root / "scripts").mkdir(parents=True)

        # Create files
        (self.project_root / "objects" / "obj_referenced" / "obj_referenced.yy").touch()
        (self.project_root / "objects" / "obj_orphaned" / "obj_orphaned.yy").touch()
        (self.project_root / "scripts" / "scr_orphaned.yy").touch()

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_trash_batches_are_unique_appendable_and_restorable(self):
        first = move_to_trash(str(self.project_root), ["objects/obj_orphaned"])
        second = move_to_trash(str(self.project_root), ["scripts/scr_orphaned.yy"])
        self.assertNotEqual(first["trash_folder"], second["trash_folder"])

        (self.project_root / "scripts" / "extra.yy").write_text("{}")
        batch = Path(second["trash_folder"]).name
        move_to_trash(str(self.project_root), ["scripts/extra.yy"], trash_name=batch)
        trash_root = self.project_root / second["trash_folder"]
        self.assertEqual(read_manifest(trash_root), ["scripts/scr_orphaned.yy", "scripts/extra.yy"])

        restored = restore_from_trash(str(self.project_root), batch)
        self.assertEqual(restored["restored_count"], 2)
        self.assertTrue((self.project_root / "scripts" / "scr_orphaned.yy").exists())
        self.assertTrue((self.project_root / "scripts" / "extra.yy").exists())
        self.assertEqual(read_manifest(trash_root), [])

    def test_orphan_cleanup_trashes_and_keeps_relocated_copy_of_missing_asset(self):
        # obj_referenced is registered but its files moved; its orphaned copy must be kept.
        relocated = self.project_root / "objects" / "Moved"
        relocated.mkdir()
        (self.project_root / "objects" / "obj_referenced" / "obj_referenced.yy").rename(relocated / "obj_referenced.yy")

        result = delete_orphan_files(str(self.project_root), fix_issues=True)

        self.assertTrue((relocated / "obj_referenced.yy").exists())
        self.assertFalse((self.project_root / "objects" / "obj_orphaned" / "obj_orphaned.yy").exists())
        self.assertIsNotNone(result["trash_folder"])
        trashed = self.project_root / result["trash_folder"] / "objects" / "obj_orphaned" / "obj_orphaned.yy"
        self.assertTrue(trashed.exists())
        self.assertTrue(any("missing" in warning for warning in result["safety_warnings"]))

    def test_purge_dry_run(self):
        class Args:
            apply = False
            keep = []
            project_root = self.test_dir

        # Should not move anything
        maint_purge_command(Args())

        self.assertTrue((self.project_root / "objects" / "obj_orphaned" / "obj_orphaned.yy").exists())
        self.assertTrue((self.project_root / "scripts" / "scr_orphaned.yy").exists())

    def test_purge_apply(self):
        class Args:
            apply = True
            keep = []
            project_root = self.test_dir

        # Should move orphaned assets to trash, and say only that (content CLI-05)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(maint_purge_command(Args()))
        self.assertIn("[OK] Moved 2 files to", out.getvalue())
        self.assertNotIn("delet", out.getvalue().lower())

        self.assertFalse((self.project_root / "objects" / "obj_orphaned" / "obj_orphaned.yy").exists())
        self.assertFalse((self.project_root / "scripts" / "scr_orphaned.yy").exists())
        self.assertTrue((self.project_root / "objects" / "obj_referenced" / "obj_referenced.yy").exists())

        # Verify trash exists
        trash_root = self.project_root / ".maintenance_trash"
        self.assertTrue(trash_root.exists())

        # Verify manifest
        trash_dirs = list(trash_root.glob("trash_*"))
        self.assertEqual(len(trash_dirs), 1)
        self.assertTrue((trash_dirs[0] / "MANIFEST.txt").exists())

    def test_purge_with_keep_patterns(self):
        # Create keep file
        with open(self.project_root / "maintenance_keep.txt", "w") as f:
            f.write("obj_orphaned\n")

        class Args:
            apply = True
            keep = ["scr_orphaned"]
            project_root = self.test_dir

        # Should keep both because of patterns
        maint_purge_command(Args())

        self.assertTrue((self.project_root / "objects" / "obj_orphaned" / "obj_orphaned.yy").exists())
        self.assertTrue((self.project_root / "scripts" / "scr_orphaned.yy").exists())

    def test_clean_orphans_removes_sprite_layer_dirs_and_sound_companions_with_posix_paths(self):
        import json
        from gms_helpers.maintenance.orphan_cleanup import _get_companion_files, delete_orphan_files

        # Create an orphan sprite with frame PNG + nested layers/<uuid>/ PNG.
        frame_uuid = "11111111-1111-1111-1111-111111111111"
        spr_dir = self.project_root / "sprites" / "spr_orphan"
        layer_dir = spr_dir / "layers" / frame_uuid
        layer_dir.mkdir(parents=True)
        (spr_dir / "spr_orphan.yy").write_text(
            json.dumps({"frames": [{"name": frame_uuid}]}),
            encoding="utf-8",
        )
        (spr_dir / f"{frame_uuid}.png").write_bytes(b"png")
        (layer_dir / "layer.png").write_bytes(b"png")

        # Create an orphan sound with a .wav companion.
        snd_dir = self.project_root / "sounds" / "snd_orphan"
        snd_dir.mkdir(parents=True)
        (snd_dir / "snd_orphan.yy").write_text("{}", encoding="utf-8")
        (snd_dir / "snd_orphan.wav").write_bytes(b"wav")

        companions = _get_companion_files("sprites/spr_orphan/spr_orphan.yy", str(self.project_root))
        self.assertTrue(all("\\" not in p for p in companions))
        self.assertIn(f"sprites/spr_orphan/{frame_uuid}.png", companions)
        self.assertIn(f"sprites/spr_orphan/layers/{frame_uuid}/layer.png", companions)

        snd_companions = _get_companion_files("sounds/snd_orphan/snd_orphan.yy", str(self.project_root))
        self.assertEqual(snd_companions, ["sounds/snd_orphan/snd_orphan.wav"])

        result = delete_orphan_files(str(self.project_root), fix_issues=True)
        self.assertEqual(result["errors"], [])
        self.assertFalse(spr_dir.exists())
        self.assertFalse(snd_dir.exists())
        self.assertIn("sprites/spr_orphan", result["deleted_directories"])
        self.assertIn("sounds/snd_orphan", result["deleted_directories"])


if __name__ == "__main__":
    unittest.main()
