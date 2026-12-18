"""Tests for cli/update_test_imports.py and cli/test_config.py (code BUILRT-03)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_configured_test_directories_resolve_real_test_suite() -> None:
    test_config = _load_module("cli_test_config", "cli/test_config.py")
    updater = _load_module("cli_update_test_imports", "cli/update_test_imports.py")

    assert test_config.TEST_DIRECTORIES == ["cli/tests/python"]
    test_files, missing_dirs = updater.find_test_files()
    assert missing_dirs == []
    assert len(test_files) > 10
    assert any(path.name == "test_update_test_imports.py" for path in test_files)


def test_dry_run_on_repo_reports_up_to_date_and_returns_zero(capsys) -> None:
    updater = _load_module("cli_update_test_imports", "cli/update_test_imports.py")

    rc = updater.update_all_test_files(dry_run=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Found 0 test files" not in out
    assert "All imports are already up to date." in out


def test_missing_test_directory_fails_loudly(tmp_path: Path, capsys) -> None:
    updater = _load_module("cli_update_test_imports", "cli/update_test_imports.py")

    rc = updater.update_all_test_files(
        dry_run=True,
        test_directories=["does/not/exist"],
        project_root=tmp_path,
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "Configured test directory not found" in out
    assert "All imports are already up to date." not in out


def test_rewrites_legacy_imports_and_respects_dry_run(tmp_path: Path) -> None:
    updater = _load_module("cli_update_test_imports", "cli/update_test_imports.py")
    tests_dir = tmp_path / "cli" / "tests" / "python"
    tests_dir.mkdir(parents=True)
    sample = tests_dir / "test_legacy.py"
    legacy_pkg = "tooling" + ".gms_helpers"
    original = (
        "from unittest.mock import patch\n"
        f"from {legacy_pkg}.asset_helper import create_script\n"
        f"@patch('{legacy_pkg}.asset_helper.create_script')\n"
        "def test_example(mock_create):\n"
        "    assert mock_create is not None\n"
    )
    sample.write_text(original, encoding="utf-8")

    rc_dry = updater.update_all_test_files(dry_run=True, test_directories=[str(tests_dir)], project_root=tmp_path)
    assert rc_dry == 0
    assert sample.read_text(encoding="utf-8") == original

    rc_apply = updater.update_all_test_files(dry_run=False, test_directories=[str(tests_dir)], project_root=tmp_path)
    assert rc_apply == 0
    updated = sample.read_text(encoding="utf-8")
    assert "from gms_helpers.asset_helper import create_script" in updated
    assert "@patch('gms_helpers.asset_helper.create_script')" in updated
    assert legacy_pkg not in updated
