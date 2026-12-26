#!/usr/bin/env python3
"""
Comprehensive test suite for auto_maintenance.py - Target: 100% Coverage
Tests all functions, edge cases, error conditions, and integration scenarios.
"""

import unittest
import tempfile
import shutil
import os
import json
from pathlib import Path
from unittest.mock import patch
import sys

# Define PROJECT_ROOT and add paths
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

# Import the module for type checking
import gms_helpers.auto_maintenance as auto_maintenance

# Import the modules to test
from gms_helpers.auto_maintenance import (
    run_auto_maintenance,
    MaintenanceResult,
    detect_multi_asset_directories,
    print_maintenance_summary,
    print_event_validation_report,
    print_event_sync_report,
    print_orphan_cleanup_report,
    validate_asset_creation_safe,
    handle_maintenance_failure,
)

from gms_helpers.maintenance.lint import LintIssue
from gms_helpers.maintenance.validate_paths import PathValidationIssue


class TestAutoMaintenanceComprehensive(unittest.TestCase):
    """Comprehensive test suite for auto_maintenance.py functions."""

    def setUp(self):
        """Set up test environment with temporary directory and mock project."""
        self.temp_dir = tempfile.mkdtemp()
        self.original_dir = os.getcwd()

        # Create basic project structure
        self._create_mock_project()

        # Change to temp directory for tests
        os.chdir(self.temp_dir)

    def tearDown(self):
        """Clean up test environment."""
        os.chdir(self.original_dir)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_mock_project(self):
        """Create a basic mock GameMaker project structure."""
        # Create project structure
        for dir_name in ["objects", "sprites", "scripts", "folders"]:
            os.makedirs(os.path.join(self.temp_dir, dir_name), exist_ok=True)

        # Create a minimal but valid .yyp file with no resources to avoid reference issues
        yyp_content = {
            "$GMProject": "",
            "resources": [],
            "folders": [
                {"id": {"name": "Objects", "path": "folders/Objects.yy"}},
                {"id": {"name": "Scripts", "path": "folders/Scripts.yy"}},
                {"id": {"name": "Sprites", "path": "folders/Sprites.yy"}},
            ],
        }

        with open(os.path.join(self.temp_dir, "TestProject.yyp"), "w") as f:
            json.dump(yyp_content, f, indent=2)

        # Create the folder files referenced in the .yyp
        for folder_name in ["Objects", "Scripts", "Sprites"]:
            self._create_folder_file(f"folders/{folder_name}.yy", folder_name)

    def _create_folder_file(self, folder_path, folder_name):
        """Create a folder .yy file."""
        folder_content = {
            "$GMFolder": "",
            "%Name": folder_name,
            "folderPath": folder_path,
            "name": folder_name,
            "resourceType": "GMFolder",
            "resourceVersion": "2.0",
        }

        folder_dir = os.path.dirname(os.path.join(self.temp_dir, folder_path))
        os.makedirs(folder_dir, exist_ok=True)

        with open(os.path.join(self.temp_dir, folder_path), "w") as f:
            json.dump(folder_content, f, indent=2)

    def _create_asset(self, asset_type, asset_name, create_files=True, valid_json=True):
        """Create an asset with its .yy file and optional companion files."""
        asset_dir = os.path.join(self.temp_dir, asset_type, asset_name)
        os.makedirs(asset_dir, exist_ok=True)

        # Create folder files
        self._create_folder_file(f"folders/{asset_type.title()}.yy", asset_type.title())

        # Create asset .yy file
        asset_content = {
            f"$GM{asset_type.title()[:-1]}": "v1",  # objects -> Object
            "%Name": asset_name,
            "name": asset_name,
            "parent": {"name": asset_type.title(), "path": f"folders/{asset_type.title()}.yy"},
            "resourceType": f"GM{asset_type.title()[:-1]}",
            "resourceVersion": "2.0",
        }

        # Add specific content based on asset type
        if asset_type == "objects":
            asset_content.update(
                {
                    "eventList": [
                        {"$GMEvent": "v1", "eventNum": 0, "eventType": 0},  # Create event
                        {"$GMEvent": "v1", "eventNum": 0, "eventType": 3},  # Step event
                    ]
                }
            )
        elif asset_type == "sprites":
            asset_content.update(
                {
                    "layers": [{"$GMImageLayer": "", "name": "default", "resourceType": "GMImageLayer"}],
                    "sequence": {"$GMSequence": ""},
                }
            )
        elif asset_type == "scripts":
            asset_content.update({"isCompatibility": False, "isDnD": False})

        yy_file_path = os.path.join(asset_dir, f"{asset_name}.yy")

        if valid_json:
            with open(yy_file_path, "w") as f:
                json.dump(asset_content, f, indent=2)
        else:
            # Create invalid JSON
            with open(yy_file_path, "w") as f:
                f.write('{"invalid": json syntax missing quote}')

        if create_files:
            # Create companion files based on asset type
            if asset_type == "objects":
                # Create GML files for events
                with open(os.path.join(asset_dir, "Create_0.gml"), "w") as f:
                    f.write("// Create event\n")
                with open(os.path.join(asset_dir, "Step_0.gml"), "w") as f:
                    f.write("// Step event\n")
            elif asset_type == "scripts":
                # Create GML script file
                with open(os.path.join(asset_dir, f"{asset_name}.gml"), "w") as f:
                    f.write(f"function {asset_name}() {{\n    // Script content\n}}")
            elif asset_type == "sprites":
                # Create sprite images
                layers_dir = os.path.join(asset_dir, "layers", "layer_uuid")
                os.makedirs(layers_dir, exist_ok=True)

                # Create main image (empty PNG file)
                with open(os.path.join(asset_dir, "sprite_uuid.png"), "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n")  # Minimal PNG header

                # Create layer image
                with open(os.path.join(layers_dir, "image_uuid.png"), "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n")  # Minimal PNG header


class TestDetectMultiAssetDirectories(TestAutoMaintenanceComprehensive):
    """Test detect_multi_asset_directories function."""

    def test_no_multi_asset_directories(self):
        """Test detection when all directories follow one-asset-per-folder rule."""
        # Create single-asset directories
        self._create_asset("objects", "o_player")
        self._create_asset("scripts", "player_move")
        self._create_asset("sprites", "spr_player")

        result = detect_multi_asset_directories(self.temp_dir)

        self.assertEqual(len(result), 0, "Should detect no multi-asset directories")

    def test_multi_asset_directory_mixed_types(self):
        """Test detection with multiple asset types in same directory."""
        # Create directory with mixed asset types (should not happen in real projects)
        mixed_dir = os.path.join(self.temp_dir, "scripts", "mixed_dir")
        os.makedirs(mixed_dir, exist_ok=True)

        # Create multiple .yy files of same type
        for script_name in ["script_a", "script_b", "script_c"]:
            asset_content = {"$GMScript": "v1", "%Name": script_name, "name": script_name, "resourceType": "GMScript"}
            with open(os.path.join(mixed_dir, f"{script_name}.yy"), "w") as f:
                json.dump(asset_content, f)

        result = detect_multi_asset_directories(self.temp_dir)

        self.assertGreater(len(result), 0, "Should detect multi-asset directory")
        directory_info = next((d for d in result if "mixed_dir" in d), None)
        self.assertIsNotNone(directory_info, "Should find the mixed directory")
        # Check for the actual format - it lists the files
        self.assertIn("script_a.yy", directory_info, "Should mention first script")
        self.assertIn("script_b.yy", directory_info, "Should mention second script")
        self.assertIn("script_c.yy", directory_info, "Should mention third script")


class TestMaintenanceResult(TestAutoMaintenanceComprehensive):
    """Test MaintenanceResult class comprehensively."""

    def test_add_lint_issues(self):
        """Test adding lint issues."""
        result = MaintenanceResult()

        # Create test lint issues
        error_issue = LintIssue(severity="error", category="json", file_path="test.yy", message="Invalid JSON")

        warning_issue = LintIssue(
            severity="warning", category="structure", file_path="test2.yy", message="Missing optional field"
        )

        result.add_lint_issues([error_issue, warning_issue])

        self.assertEqual(len(result.lint_issues), 2)
        self.assertTrue(result.has_errors, "Error issue should set has_errors flag")

    def test_add_path_issues(self):
        """Test adding path validation issues."""
        result = MaintenanceResult()

        # Create test path issues
        error_issue = PathValidationIssue(
            asset_name="test_asset",
            asset_path="assets/test_asset.yy",
            issue_type="missing_folder",
            severity="error",
            referenced_folder="folders/missing.yy",
        )

        result.add_path_issues([error_issue])

        self.assertEqual(len(result.path_issues), 1)
        self.assertTrue(result.has_errors, "Path error should set has_errors flag")

    def test_set_comma_fixes(self):
        """Test setting comma fixes data."""
        result = MaintenanceResult()

        comma_data = [("file1.yy", True, "Valid JSON"), ("file2.yy", False, "Invalid JSON syntax")]

        result.set_comma_fixes(comma_data)

        self.assertEqual(len(result.json_issues), 2)
        self.assertEqual(result.json_issues, comma_data)
        self.assertTrue(result.has_errors, "Failed JSON validation should set has_errors")

    def test_set_orphan_data(self):
        """Test setting orphan data."""
        result = MaintenanceResult()

        orphaned = ["path1.yy", "path2.gml"]
        missing = ["missing1.yy"]

        result.set_orphan_data(orphaned, missing)

        self.assertEqual(len(result.orphaned_assets), 2)
        self.assertEqual(len(result.missing_assets), 1)
        self.assertEqual(result.orphaned_assets, orphaned)
        self.assertEqual(result.missing_assets, missing)
        self.assertTrue(result.has_errors, "Missing assets should set has_errors")

    def test_complex_flag_computation(self):
        """Test complex scenarios for error flag computation."""
        result = MaintenanceResult()

        # Start with no issues
        self.assertFalse(result.has_errors)

        # Add warnings only (no errors)
        warning_issue = LintIssue(severity="warning", category="style", file_path="test.yy", message="Minor issue")
        result.add_lint_issues([warning_issue])

        self.assertFalse(result.has_errors, "Warnings should not set has_errors")

        # Add errors
        error_issue = LintIssue(severity="error", category="syntax", file_path="test2.yy", message="Critical issue")
        result.add_lint_issues([error_issue])

        self.assertTrue(result.has_errors, "Errors should set has_errors flag")


class TestValidateAssetCreationSafe(TestAutoMaintenanceComprehensive):
    """Test validate_asset_creation_safe function comprehensively."""

    def test_clean_result_is_safe(self):
        """Test that validate_asset_creation_safe works with clean result."""
        result = MaintenanceResult()
        safe = validate_asset_creation_safe(result)
        self.assertTrue(safe, "Clean result should be safe")

    def test_error_result_is_not_safe(self):
        """Test that validate_asset_creation_safe works with error result."""
        result = MaintenanceResult()
        result.has_errors = True
        safe = validate_asset_creation_safe(result)
        self.assertFalse(safe, "Result with errors should not be safe")


class TestPrintFunctions(TestAutoMaintenanceComprehensive):
    """Test all print functions comprehensively."""

    def test_print_maintenance_summary_with_errors(self):
        """Test print_maintenance_summary with errors."""
        result = MaintenanceResult()

        # Add lint issues
        error_issue = LintIssue(severity="error", category="json", file_path="test.yy", message="Critical error")
        result.add_lint_issues([error_issue])

        with patch("builtins.print") as mock_print:
            print_maintenance_summary(result)

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("Lint issues:", printed_output, "Should show lint issues count")

    def test_print_event_validation_report_with_issues(self):
        """Test print_event_validation_report with various issues."""
        validation_issues = {"o_player": {"errors": ["Missing Create event"]}, "o_enemy": {"warnings": ["Style issue"]}}

        with patch("builtins.print") as mock_print:
            print_event_validation_report(validation_issues)

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("o_player", printed_output, "Should mention object with errors")
            self.assertIn("o_enemy", printed_output, "Should mention object with warnings")

    def test_print_event_sync_report_all_scenarios(self):
        """Test print_event_sync_report with all stat combinations."""
        # Test scenario: Issues found and fixed
        stats = {
            "objects_processed": 5,
            "orphaned_found": 3,
            "orphaned_fixed": 3,
            "missing_found": 2,
            "missing_fixed": 2,
        }

        with patch("builtins.print") as mock_print:
            print_event_sync_report(stats)

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("5", printed_output, "Should show objects processed")

    def test_print_orphan_cleanup_report_all_scenarios(self):
        """Test print_orphan_cleanup_report with various cleanup scenarios."""
        # Test scenario: Files deleted successfully
        stats = {"total_deleted": 5, "deleted_directories": ["dir1", "dir2"]}

        with patch("builtins.print") as mock_print:
            print_orphan_cleanup_report(stats)

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("5", printed_output, "Should show deletion count")


class TestHandleMaintenanceFailure(TestAutoMaintenanceComprehensive):
    """Test handle_maintenance_failure function comprehensively."""

    def test_handle_failure_with_result(self):
        """Test handle_maintenance_failure with a result object."""
        result = MaintenanceResult()
        result.has_errors = True
        result.missing_assets = ["test.yy"]

        with patch("builtins.print") as mock_print:
            success = handle_maintenance_failure("Operation", result)

            self.assertFalse(success, "Should return False for failures")

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("Operation aborted", printed_output)
            self.assertIn("missing assets detected", printed_output)

    def test_handle_failure_with_json_errors(self):
        """Test handle_maintenance_failure with JSON errors."""
        result = MaintenanceResult()
        result.set_comma_fixes([("test.yy", False, "Error")])

        with patch("builtins.print") as mock_print:
            success = handle_maintenance_failure("JSON Validation", result)

            self.assertFalse(success)
            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
            self.assertIn("Invalid JSON syntax", printed_output)


class TestRunAutoMaintenanceIntegration(TestAutoMaintenanceComprehensive):
    """Test run_auto_maintenance function integration scenarios."""

    def test_run_auto_maintenance_verbose_mode(self):
        """Test run_auto_maintenance with verbose output."""
        self._create_asset("objects", "o_test", create_files=True, valid_json=True)

        with patch("builtins.print") as mock_print:
            result = run_auto_maintenance(self.temp_dir, fix_issues=False, verbose=True)

            printed_output = "\n".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)

            # Verify verbose output contains expected sections
            self.assertIn("[MAINT]", printed_output, "Should show maintenance progress")

    def test_run_auto_maintenance_configuration_override(self):
        """Test run_auto_maintenance with configuration parameter overrides."""
        self._create_asset("objects", "o_test", create_files=True, valid_json=True)

        # Test explicit parameter values override config
        result_no_fix = run_auto_maintenance(self.temp_dir, fix_issues=False, verbose=False)
        result_fix = run_auto_maintenance(self.temp_dir, fix_issues=True, verbose=True)

        # Both should succeed, but different modes
        self.assertIsInstance(result_no_fix, MaintenanceResult)
        self.assertIsInstance(result_fix, MaintenanceResult)


class TestAutoMaintenanceEdgeCases(TestAutoMaintenanceComprehensive):
    """Test edge cases and error conditions for auto_maintenance functions."""

    def test_maintenance_result_edge_cases(self):
        """Test MaintenanceResult edge cases."""
        result = MaintenanceResult()

        # Test adding empty lists
        result.add_lint_issues([])
        result.add_path_issues([])
        result.set_comma_fixes([])
        result.set_orphan_data([], [])

        # Should remain in clean state
        self.assertFalse(result.has_errors)

        # Should handle empty dict gracefully

        # Complex projects may have warnings, but should handle them gracefully

    def test_destructive_steps_are_skipped_when_validation_has_errors(self):
        """With validation errors, fix mode must not clean, trash or write anything."""
        with (
            patch.object(
                auto_maintenance, "find_missing_assets", return_value=[("objects/o_gone/o_gone.yy", "object")]
            ),
            patch("gms_helpers.maintenance.event_sync.sync_all_object_events") as sync_events,
            patch("gms_helpers.maintenance.clean_unused_assets.clean_unused_folders", return_value=(0, 0)) as clean,
            patch("gms_helpers.maintenance.clean_unused_assets.clean_old_yy_files", return_value=(0, 0)) as old_files,
            patch.object(auto_maintenance, "delete_orphan_files", return_value={}) as orphans,
        ):
            sync_events.return_value = {
                "objects_processed": 0,
                "orphaned_found": 0,
                "orphaned_fixed": 0,
                "missing_found": 0,
                "missing_created": 0,
            }
            result = run_auto_maintenance(self.temp_dir, fix_issues=True, verbose=False)

        self.assertTrue(result.has_errors)
        self.assertTrue(result.destructive_fixes_skipped)
        self.assertTrue(sync_events.call_args.kwargs["dry_run"])
        clean.assert_called()
        self.assertTrue(all(call.kwargs["do_delete"] is False for call in clean.call_args_list))
        self.assertFalse(old_files.call_args.kwargs["do_delete"])
        self.assertFalse(orphans.call_args.kwargs["fix_issues"])

    def test_maintenance_with_corrupted_project_file(self):
        """Test auto maintenance behavior with corrupted project file."""
        # Corrupt the main project file
        yyp_file = None
        for file in os.listdir(self.temp_dir):
            if file.endswith(".yyp"):
                yyp_file = file
                break

        if yyp_file:
            with open(os.path.join(self.temp_dir, yyp_file), "w") as f:
                f.write('{"corrupted": json syntax error}')

        # run_auto_maintenance handles errors gracefully and returns a result even with corrupted files
        # It may return a result with has_errors=True or degraded_mode=True
        result = run_auto_maintenance(self.temp_dir, fix_issues=False, verbose=False)
        self.assertIsInstance(result, MaintenanceResult)
        # A corrupted project file should result in errors
        self.assertTrue(
            result.has_errors or result.degraded_mode, "Corrupted project file should cause errors or degraded mode"
        )


if __name__ == "__main__":
    unittest.main()


class TestAutoMaintenanceFullCoverage(unittest.TestCase):
    """Additional tests to achieve 100% coverage for auto_maintenance.py"""

    def setUp(self):
        """Set up test environment."""
        self.temp_dir = tempfile.mkdtemp()

        # Create basic project structure (but NOT scripts directory for testing)
        os.makedirs(os.path.join(self.temp_dir, "objects"), exist_ok=True)
        os.makedirs(os.path.join(self.temp_dir, "sprites"), exist_ok=True)
        # Intentionally NOT creating scripts directory to test the continue statement

        # Create a minimal .yyp file
        project_data = {"resources": [], "folders": []}
        with open(os.path.join(self.temp_dir, "test_project.yyp"), "w") as f:
            json.dump(project_data, f, indent=2)

    def tearDown(self):
        """Clean up test environment."""
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_detect_multi_asset_directories_missing_dir(self):
        """Test detect_multi_asset_directories with missing asset directories."""
        from gms_helpers.auto_maintenance import detect_multi_asset_directories

        # This will exercise the continue statement when scripts directory doesn't exist
        result = detect_multi_asset_directories(self.temp_dir)

        # Should return empty list since no directories have multiple .yy files
        self.assertEqual(result, [])

    def test_detect_multi_asset_with_multiple_yy_files(self):
        """Test detect_multi_asset_directories when directories have multiple .yy files."""
        from gms_helpers.auto_maintenance import detect_multi_asset_directories
        import os

        # Create a directory with multiple .yy files
        multi_dir = os.path.join(self.temp_dir, "objects", "multi_asset")
        os.makedirs(multi_dir, exist_ok=True)

        # Create multiple .yy files
        with open(os.path.join(multi_dir, "asset1.yy"), "w") as f:
            f.write('{"test": "data1"}')
        with open(os.path.join(multi_dir, "asset2.yy"), "w") as f:
            f.write('{"test": "data2"}')

        # Test detection
        result = detect_multi_asset_directories(self.temp_dir)

        # Should find the multi-asset directory
        self.assertEqual(len(result), 1)
        self.assertIn("objects/multi_asset", result[0])
        self.assertIn("asset1.yy", result[0])
        self.assertIn("asset2.yy", result[0])
