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
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers import gms
from gms_helpers.exceptions import ValidationError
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
        ok = gms.main()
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


if __name__ == "__main__":
    unittest.main()
