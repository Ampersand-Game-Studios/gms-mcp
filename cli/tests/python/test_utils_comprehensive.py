#!/usr/bin/env python3
"""
Comprehensive test suite for utils.py - Target: 90%+ Coverage
Tests all utility functions, error conditions, edge cases, and cross-platform scenarios.
"""

import unittest
import tempfile
import shutil
import os
import json
import stat
import sys
from pathlib import Path
from unittest.mock import patch

# Add src directory to Python path
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

# Import all functions to test
from gms_helpers.utils import (
    strip_trailing_commas,
    load_json_loose,
    save_pretty_json,
    save_pretty_json_gm,
    save_json_loose,
    save_json,
    find_yyp,
    ensure_directory,
    verify_parent_path_exists,
    insert_into_resources,
    insert_into_folders,
    generate_uuid,
    create_dummy_png,
    load_json,
    add_trailing_commas,
    validate_name,
    find_yyp_file,
    check_resource_conflicts,
    find_duplicate_resources,
    dedupe_resources,
    update_yyp_file,
    validate_parent_path,
    remove_folder_from_yyp,
)
from gms_helpers.exceptions import AmbiguousProjectError, ProjectNotFoundError, ValidationError


class TestUtilsComprehensive(unittest.TestCase):
    """Comprehensive test suite for utils module."""

    def setUp(self):
        """Set up test environment with temporary directory."""
        self.temp_dir = tempfile.mkdtemp()
        self.project_root = Path(self.temp_dir)

        # Create basic project structure
        for folder in ["scripts", "objects", "sprites", "rooms", "folders"]:
            (self.project_root / folder).mkdir(exist_ok=True)

    def tearDown(self):
        """Clean up test environment."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_test_json_file(self, filename, data, trailing_commas=False):
        """Helper to create JSON test files."""
        file_path = self.project_root / filename
        json_str = json.dumps(data, indent=2)

        if trailing_commas:
            # Add trailing commas for GameMaker format
            json_str = json_str.replace("{\n  ", "{\n  ").replace("\n}", ",\n}")
            json_str = json_str.replace("[\n  ", "[\n  ").replace("\n]", ",\n]")

        file_path.write_text(json_str, encoding="utf-8")
        return file_path

    def _create_test_yyp_file(self, name="TestProject"):
        """Helper to create a basic .yyp file."""
        yyp_data = {
            "$GMProject": "",
            "%Name": name,
            "name": name,
            "resources": [],
            "folders": [],
            "resourceType": "GMProject",
            "resourceVersion": "2.0",
        }

        yyp_path = self.project_root / f"{name}.yyp"
        with open(yyp_path, "w") as f:
            json.dump(yyp_data, f, indent=2)

        return yyp_path


class TestJSONUtilities(TestUtilsComprehensive):
    """Test JSON utility functions."""

    def test_strip_trailing_commas_basic(self):
        """Test basic trailing comma removal."""
        test_cases = [
            ('{"a": 1,}', '{"a": 1}'),
            ("[1, 2, 3,]", "[1, 2, 3]"),
            ('{"a": [1, 2,], "b": 3,}', '{"a": [1, 2], "b": 3}'),
            ('{"a": 1}', '{"a": 1}'),  # No trailing commas
            ("[]", "[]"),  # Empty array
            ("{}", "{}"),  # Empty object
        ]

        for input_text, expected in test_cases:
            with self.subTest(input_text=input_text):
                result = strip_trailing_commas(input_text)
                self.assertEqual(result, expected)

    def test_strip_trailing_commas_preserves_commas_inside_strings(self):
        raw = '{"array_marker": ",]", "object_marker": ",}", "escaped_quote": "\\",]", "items": [1,],}'

        stripped = strip_trailing_commas(raw)

        self.assertEqual(
            stripped,
            '{"array_marker": ",]", "object_marker": ",}", "escaped_quote": "\\",]", "items": [1]}',
        )
        self.assertEqual(json.loads(stripped)["escaped_quote"], '",]')

    def test_load_json_loose_trailing_commas(self):
        """Test loading JSON files with trailing commas."""
        json_content = """
        {
            "name": "test",
            "resources": [
                {"id": 1,},
                {"id": 2,},
            ],
            "version": "1.0",
        }
        """

        json_file = self.project_root / "trailing.json"
        json_file.write_text(json_content, encoding="utf-8")

        result = load_json_loose(json_file)

        self.assertEqual(result["name"], "test")
        self.assertEqual(len(result["resources"]), 2)
        self.assertEqual(result["version"], "1.0")

    def test_load_json_loose_invalid_json(self):
        """Test loading invalid JSON files - should return None instead of raising exception."""
        invalid_json = "{ invalid json content"
        json_file = self.project_root / "invalid.json"
        json_file.write_text(invalid_json, encoding="utf-8")

        # load_json_loose should return None for invalid JSON, not raise exception
        result = load_json_loose(json_file)
        self.assertIsNone(result)

    def test_save_pretty_json_basic(self):
        """Test saving JSON with pretty formatting."""
        test_data = {"name": "test", "items": [1, 2, 3]}
        json_file = self.project_root / "output.json"

        save_pretty_json(json_file, test_data)

        # Verify file was created and contains correct data
        self.assertTrue(json_file.exists())

        with open(json_file) as f:
            loaded_data = json.load(f)

        self.assertEqual(loaded_data, test_data)

    def test_save_pretty_json_gm_basic(self):
        """Test saving JSON with GameMaker-style trailing commas."""
        test_data = {"name": "test", "items": [1, 2, 3]}
        json_file = self.project_root / "output_gm.json"

        save_pretty_json_gm(json_file, test_data)

        # Verify file was created
        self.assertTrue(json_file.exists())

        # Read the raw content to check for trailing commas
        content = json_file.read_text(encoding="utf-8")

        # Should contain trailing commas - check for them after values
        self.assertIn("3,", content)  # Last array item should have comma
        self.assertIn("],", content)  # Array closing should have comma

    def test_save_json_loose_preserves_existing_compact_style(self):
        json_file = self.project_root / "compact.yy"
        json_file.write_text('{"name":"room","layers":[]}', encoding="utf-8")

        save_json_loose(json_file, {"name": "room", "layers": [], "visible": True})

        content = json_file.read_text(encoding="utf-8")
        self.assertNotIn("\n", content)
        self.assertEqual(content, '{"name":"room","layers":[],"visible":true}')

    def test_save_json_loose_preserves_compact_trailing_commas_and_strings(self):
        json_file = self.project_root / "compact_trailing.yy"
        json_file.write_text('{"name":"room","marker":",}","layers":[],}', encoding="utf-8")
        data = {"name": "room", "marker": ",}", "layers": [], "visible": True}

        save_json_loose(json_file, data)

        content = json_file.read_text(encoding="utf-8")
        self.assertEqual(content, '{"name":"room","marker":",}","layers":[],"visible":true,}')
        self.assertEqual(json.loads(strip_trailing_commas(content)), data)

    def test_save_json_loose_preserves_compact_file_with_final_newline(self):
        data = {"name": "room", "layers": [], "visible": True}

        for label, line_ending in (("lf", b"\n"), ("crlf", b"\r\n")):
            with self.subTest(line_ending=label):
                json_file = self.project_root / f"compact_newline_{label}.yy"
                json_file.write_bytes(b'{"name":"room","layers":[],}' + line_ending)

                save_json_loose(json_file, data)

                self.assertEqual(
                    json_file.read_bytes(),
                    b'{"name":"room","layers":[],"visible":true,}' + line_ending,
                )

    def test_save_json_loose_preserves_space_indentation_and_no_final_newline(self):
        json_file = self.project_root / "spaces.yy"
        json_file.write_text('{\n    "name": "room",\n}', encoding="utf-8")
        data = {"name": "room", "marker": ",["}

        save_json_loose(json_file, data)

        content = json_file.read_text(encoding="utf-8")
        self.assertTrue(content.startswith('{\n    "name"'))
        self.assertFalse(content.endswith("\n"))
        self.assertIn('"marker": ",[",', content)
        self.assertEqual(json.loads(strip_trailing_commas(content)), data)

    def test_save_json_loose_preserves_crlf_tab_indentation_and_final_newline(self):
        json_file = self.project_root / "tabs_crlf.yy"
        json_file.write_bytes(b'{\r\n\t"name": "room",\r\n\t"layers": [],\r\n}\r\n')
        data = {"name": "room", "marker": ",]", "layers": ["ends with ,}"]}

        save_json_loose(json_file, data)

        content = json_file.read_bytes().decode("utf-8")
        self.assertTrue(content.startswith('{\r\n\t"name"'))
        self.assertNotIn("\n", content.replace("\r\n", ""))
        self.assertTrue(content.endswith("\r\n"))
        self.assertIn('\t"marker": ",]",\r\n', content)
        self.assertIn('\t\t"ends with ,}",\r\n', content)
        self.assertEqual(json.loads(strip_trailing_commas(content)), data)

    def test_add_trailing_commas(self):
        """Test adding trailing commas to JSON strings."""
        # Test with multi-line JSON (which is what the function expects)
        input_json = '{\n  "name": "test",\n  "value": 42\n}'
        expected = '{\n  "name": "test",\n  "value": 42,\n}'

        result = add_trailing_commas(input_json)
        self.assertEqual(result, expected)

        # Test with array
        input_array = '[\n  "item1",\n  "item2"\n]'
        expected_array = '[\n  "item1",\n  "item2",\n]'

        result_array = add_trailing_commas(input_array)
        self.assertEqual(result_array, expected_array)

    def test_load_json_missing_file(self):
        """Test loading non-existent JSON file."""
        missing_file = str(self.project_root / "missing.json")

        with self.assertRaises(FileNotFoundError):
            load_json(missing_file)


class TestProjectManagement(TestUtilsComprehensive):
    """Test project management utilities."""

    def test_find_yyp_success(self):
        """Test finding .yyp file successfully."""
        yyp_file = self._create_test_yyp_file("TestProject")

        result = find_yyp(self.project_root)
        self.assertEqual(result, yyp_file)

    def test_find_yyp_missing(self):
        """Test finding .yyp file when none exists - should raise ProjectNotFoundError."""
        with self.assertRaises(ProjectNotFoundError):
            find_yyp(self.project_root)

    def test_find_yyp_multiple_files(self):
        """Test finding .yyp file when multiple exist."""
        yyp1 = self._create_test_yyp_file("Project1")
        yyp2 = self._create_test_yyp_file("Project2")

        # Two project files make the project ambiguous: refuse instead of guessing.
        with self.assertRaises(AmbiguousProjectError) as raised:
            find_yyp(self.project_root)
        self.assertEqual(raised.exception.details["yyp_files"], sorted([yyp1.name, yyp2.name]))

    def test_find_yyp_file_function(self):
        """Test the find_yyp_file function."""
        # Change to project directory
        original_cwd = os.getcwd()
        try:
            os.chdir(self.project_root)

            # Create .yyp file
            self._create_test_yyp_file("TestProject")

            result = find_yyp_file()
            self.assertIsInstance(result, str)
            self.assertTrue(result.endswith(".yyp"))

        finally:
            os.chdir(original_cwd)

    def test_find_yyp_file_missing(self):
        """Test find_yyp_file when no .yyp exists - should raise ProjectNotFoundError."""
        original_cwd = os.getcwd()
        try:
            os.chdir(self.project_root)

            with self.assertRaises(ProjectNotFoundError):
                find_yyp_file()

        finally:
            os.chdir(original_cwd)

    def test_ensure_directory_new(self):
        """Test creating new directory."""
        new_dir = self.project_root / "new_folder" / "subfolder"

        ensure_directory(new_dir)

        self.assertTrue(new_dir.exists())
        self.assertTrue(new_dir.is_dir())

    def test_ensure_directory_existing(self):
        """Test ensuring existing directory."""
        existing_dir = self.project_root / "existing"
        existing_dir.mkdir()

        # Should not raise error
        ensure_directory(existing_dir)

        self.assertTrue(existing_dir.exists())

    def test_verify_parent_path_exists_valid(self):
        """Test verifying existing parent path."""
        yyp_data = {"folders": [{"folderPath": "folders/TestFolder.yy"}, {"folderPath": "folders/SubFolder.yy"}]}

        result = verify_parent_path_exists(yyp_data, "folders/TestFolder.yy")
        self.assertTrue(result)

    def test_verify_parent_path_exists_invalid(self):
        """Test verifying non-existent parent path."""
        yyp_data = {"folders": [{"folderPath": "folders/TestFolder.yy"}]}

        result = verify_parent_path_exists(yyp_data, "folders/MissingFolder.yy")
        self.assertFalse(result)

    def test_verify_parent_path_exists_empty_path(self):
        """Test verifying empty parent path."""
        yyp_data = {"folders": []}

        result = verify_parent_path_exists(yyp_data, "")
        self.assertTrue(result)  # Empty path is considered valid


class TestResourceManagement(TestUtilsComprehensive):
    """Test resource management utilities."""

    def test_insert_into_resources_empty_list(self):
        """Test inserting into empty resources list."""
        resources = []

        insert_into_resources(resources, "asset1", "scripts/asset1/asset1.yy")

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["id"]["name"], "asset1")

    def test_insert_into_folders_duplicate(self):
        """Test inserting duplicate folder."""
        folders = [{"folderPath": "folders/FolderA.yy"}]

        # Insert same folder again
        insert_into_folders(folders, "FolderA", "folders/FolderA.yy")

        # Should still only have one entry
        self.assertEqual(len(folders), 1)

    def test_check_resource_conflicts_no_conflict(self):
        """Test checking for resource conflicts with no conflicts."""
        yyp_data = {"resources": [{"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}}]}

        can_create, conflict_type, message = check_resource_conflicts(yyp_data, "asset2", "scripts/asset2/asset2.yy")
        self.assertTrue(can_create)
        self.assertIsNone(conflict_type)

    def test_check_resource_conflicts_name_conflict(self):
        """Test checking for resource conflicts with name collision."""
        yyp_data = {"resources": [{"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}}]}

        can_create, conflict_type, message = check_resource_conflicts(
            yyp_data, "asset1", "scripts/asset1_copy/asset1.yy"
        )
        self.assertFalse(can_create)
        self.assertEqual(conflict_type, "name_conflict")

    def test_check_resource_conflicts_path_conflict(self):
        """Test checking for resource conflicts with path collision."""
        yyp_data = {"resources": [{"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}}]}

        can_create, conflict_type, message = check_resource_conflicts(yyp_data, "asset2", "scripts/asset1/asset1.yy")
        self.assertFalse(can_create)
        self.assertEqual(conflict_type, "path_conflict")

    def test_find_duplicate_resources_none(self):
        """Test finding duplicates when none exist."""
        yyp_data = {
            "resources": [
                {"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}},
                {"id": {"name": "asset2", "path": "scripts/asset2/asset2.yy"}},
            ]
        }

        duplicates = find_duplicate_resources(yyp_data)
        self.assertEqual(len(duplicates), 0)

    def test_find_duplicate_resources_names(self):
        """Test finding duplicate resource names."""
        yyp_data = {
            "resources": [
                {"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}},
                {"id": {"name": "asset1", "path": "scripts/asset1_copy/asset1.yy"}},
            ]
        }

        duplicates = find_duplicate_resources(yyp_data)
        self.assertGreater(len(duplicates), 0)

    @patch("builtins.input")
    def test_dedupe_resources_interactive_yes(self, mock_input):
        """Test deduplicating resources with user confirmation."""
        mock_input.return_value = "a"  # Choose 'a' to keep first entry

        yyp_data = {
            "resources": [
                {"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}},
                {"id": {"name": "asset1", "path": "scripts/asset1_copy/asset1.yy"}},
            ]
        }

        result_data, removed_count, report = dedupe_resources(yyp_data, interactive=True)

        # Should remove duplicates
        self.assertEqual(len(result_data["resources"]), 1)

    def test_dedupe_resources_non_interactive(self):
        """Test deduplicating resources without interaction."""
        yyp_data = {
            "resources": [
                {"id": {"name": "asset1", "path": "scripts/asset1/asset1.yy"}},
                {"id": {"name": "asset1", "path": "scripts/asset1_copy/asset1.yy"}},
            ]
        }

        result_data, removed_count, report = dedupe_resources(yyp_data, interactive=False)

        # Should remove duplicates
        self.assertEqual(len(result_data["resources"]), 1)


class TestValidationUtilities(TestUtilsComprehensive):
    """Test validation utility functions."""

    def setUp(self):
        """Set up test environment and clear naming config cache."""
        super().setUp()
        from gms_helpers.naming_config import NamingConfig

        NamingConfig.clear_cache()

    def tearDown(self):
        """Clean up and clear naming config cache."""
        from gms_helpers.naming_config import NamingConfig

        NamingConfig.clear_cache()
        super().tearDown()

    def test_validate_name_script_valid(self):
        """Test script name validation with valid names."""
        valid_names = ["script_name", "my_script_123", "snake_case_name", "simple"]

        for name in valid_names:
            with self.subTest(name=name):
                # Should not raise any exception for valid names
                try:
                    validate_name(name, "script")
                except ValueError:
                    self.fail(f"validate_name raised ValueError for valid name: {name}")

    def test_validate_name_script_invalid(self):
        """Test script name validation with invalid names."""
        invalid_names = [
            "",  # Empty
            "CamelCase",  # Not snake_case (without constructor flag)
            "invalid-hyphen",  # Hyphen not allowed
            "invalid space",  # Space not allowed
            "invalid@symbol",  # Special character
            "123_start",  # Starting with number
        ]

        for name in invalid_names:
            with self.subTest(name=name):
                # Should raise ValueError for invalid names
                with self.assertRaises(ValueError):
                    validate_name(name, "script")

    def test_validate_name_object_valid(self):
        """Test object name validation with valid names."""
        valid_names = ["o_player", "o_enemy_zombie", "o_item_123"]

        for name in valid_names:
            with self.subTest(name=name):
                # Should not raise any exception for valid names
                try:
                    validate_name(name, "object")
                except ValueError:
                    self.fail(f"validate_name raised ValueError for valid name: {name}")

    def test_validate_name_object_invalid(self):
        """Test object name validation with invalid names."""
        invalid_names = [
            "",  # Empty
            "player",  # Missing o_ prefix
            "object_player",  # Wrong prefix
            "o_invalid space",  # Space
            "o_invalid@symbol",  # Special character
        ]

        for name in invalid_names:
            with self.subTest(name=name):
                # Should raise ValueError for invalid names
                with self.assertRaises(ValueError):
                    validate_name(name, "object")

    def test_validate_name_unsupported_type(self):
        """Test validation with unsupported asset type."""
        # Unsupported types should succeed (no validation rules)
        try:
            validate_name("test_name", "unsupported_type")
        except ValueError:
            self.fail("validate_name raised ValueError for unsupported asset type")

    def test_validate_name_with_custom_config(self):
        """Test validate_name respects custom config settings."""
        import tempfile
        import json
        from gms_helpers.naming_config import NamingConfig, PROJECT_CONFIG_FILE

        # Create a temp directory with custom config
        temp_dir = tempfile.mkdtemp()
        try:
            # Create custom config that uses obj_ prefix for objects
            config_path = Path(temp_dir) / PROJECT_CONFIG_FILE
            custom_config = {"naming": {"rules": {"object": {"prefix": "obj_", "pattern": "^obj_[a-z0-9_]*$"}}}}
            with open(config_path, "w") as f:
                json.dump(custom_config, f)

            # Load config from this directory
            config = NamingConfig(temp_dir)

            # obj_player should be valid with custom config
            try:
                validate_name("obj_player", "object", config=config)
            except ValueError:
                self.fail("validate_name rejected obj_player with custom config")

            # o_player should be invalid with custom config
            with self.assertRaises(ValueError):
                validate_name("o_player", "object", config=config)
        finally:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_validate_name_with_disabled_naming(self):
        """Test validate_name skips validation when naming is disabled."""
        import tempfile
        import json
        from gms_helpers.naming_config import NamingConfig, PROJECT_CONFIG_FILE

        # Create a temp directory with naming disabled
        temp_dir = tempfile.mkdtemp()
        try:
            config_path = Path(temp_dir) / PROJECT_CONFIG_FILE
            disabled_config = {"naming": {"enabled": False}}
            with open(config_path, "w") as f:
                json.dump(disabled_config, f)

            config = NamingConfig(temp_dir)

            # Any name should be valid when naming is disabled
            try:
                validate_name("any_name_at_all", "object", config=config)
                validate_name("NoPrefix", "sprite", config=config)
            except ValueError:
                self.fail("validate_name raised ValueError when naming is disabled")
        finally:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_validate_parent_path_valid(self):
        """Test validating valid parent paths."""
        # For empty path, it should return True since the function handles it specially
        result = validate_parent_path("")
        self.assertTrue(result)

        # For other paths, we need actual folder data - skip as they require project context


class TestFileUtilities(TestUtilsComprehensive):
    """Test file utility functions."""

    def test_generate_uuid_basic(self):
        """Test UUID generation."""
        uuid1 = generate_uuid()
        uuid2 = generate_uuid()

        # Should be different UUIDs
        self.assertNotEqual(uuid1, uuid2)

        # Should be valid UUID format (simple check)
        self.assertEqual(len(uuid1), 32)  # UUID without hyphens
        self.assertTrue(all(c in "0123456789abcdef" for c in uuid1))

    def test_create_dummy_png_custom_dimensions(self):
        """Test creating dummy PNG with custom dimensions."""
        png_path = self.project_root / "custom.png"

        create_dummy_png(png_path, width=128, height=256)

        # Verify PNG file was created
        self.assertTrue(png_path.exists())
        # Verify it's a valid PNG file
        with open(png_path, "rb") as f:
            signature = f.read(8)
            f.seek(16)
            width = int.from_bytes(f.read(4), "big")
            height = int.from_bytes(f.read(4), "big")
        self.assertEqual(signature, bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]))
        self.assertEqual(width, 128)
        self.assertEqual(height, 256)


class TestErrorConditions(TestUtilsComprehensive):
    """Test error conditions and edge cases."""

    def test_load_json_loose_permission_error(self):
        """Test loading JSON file with permission error."""
        json_file = self.project_root / "restricted.json"
        json_file.write_text('{"test": "data"}', encoding="utf-8")
        with patch("gms_helpers.utils._read_text_preserving_newlines", side_effect=PermissionError("No permission")):
            with self.assertRaises(PermissionError):
                load_json_loose(json_file)

    def test_save_pretty_json_permission_error(self):
        """Test saving JSON to directory without write permissions."""
        test_data = {"test": "data"}

        readonly_dir = self.project_root / "readonly"
        readonly_dir.mkdir()
        json_file = readonly_dir / "test.json"
        with patch("gms_helpers.utils.atomic_write_text", side_effect=PermissionError("No permission")):
            with self.assertRaises(PermissionError):
                save_pretty_json(json_file, test_data)

    def test_save_json_directory_creation(self):
        """Test save_json creating directories when they don't exist."""
        test_data = {"test": "data"}
        json_file = str(self.project_root / "new_dir" / "subdir" / "test.json")

        save_json(test_data, json_file)

        # Verify file and directories were created
        self.assertTrue(Path(json_file).exists())

        # Verify content
        loaded_data = load_json(json_file)
        self.assertEqual(loaded_data, test_data)

    def test_insert_into_resources_malformed_list(self):
        """Test inserting into malformed resources list."""
        # Resources list with missing required fields
        resources = [
            {"name": "incomplete_resource"},  # Missing 'id' structure
            {"id": {"name": "valid_resource", "path": "scripts/valid/valid.yy"}},
        ]

        # Should still work, handling malformed entries gracefully
        initial_length = len(resources)
        insert_into_resources(resources, "new_asset", "scripts/new/new.yy")

        # Should have added the new resource
        self.assertGreater(len(resources), initial_length)

    def test_verify_parent_path_malformed_yyp(self):
        """Test verifying parent path with malformed yyp data."""
        malformed_yyp = {
            # Missing 'folders' key
            "resources": []
        }

        # Should handle missing folders gracefully
        result = verify_parent_path_exists(malformed_yyp, "folders/test.yy")
        self.assertFalse(result)


class TestCrossPlatformCompatibility(TestUtilsComprehensive):
    """Test cross-platform compatibility scenarios."""

    def test_unicode_file_names(self):
        """Test handling Unicode in file names."""
        unicode_data = {"name": "tëst", "value": "ünïcødë"}
        json_file = self.project_root / "unicode_测试.json"

        # Should handle Unicode file names
        save_pretty_json(json_file, unicode_data)
        self.assertTrue(json_file.exists())

        # Should load Unicode content correctly
        loaded_data = load_json_loose(json_file)
        self.assertEqual(loaded_data, unicode_data)


if __name__ == "__main__":
    unittest.main()


class TestUtilsFullCoverage(unittest.TestCase):
    """Additional tests to achieve 100% coverage for utils.py"""

    def setUp(self):
        """Clear naming config cache for test isolation."""
        from gms_helpers.naming_config import NamingConfig

        NamingConfig.clear_cache()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temp_dir.name)

    def tearDown(self):
        """Clear naming config cache after tests."""
        from gms_helpers.naming_config import NamingConfig

        NamingConfig.clear_cache()
        self.temp_dir.cleanup()

    def test_validate_name_all_asset_types(self):
        """Test validate_name for all asset types with invalid names."""
        from gms_helpers.utils import validate_name

        # Test invalid font name - error should mention the asset type or prefix
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_font", "font")
        error_msg = str(cm.exception).lower()
        self.assertTrue("font" in error_msg or "fnt_" in error_msg)

        # Test invalid shader name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_shader", "shader")
        error_msg = str(cm.exception).lower()
        self.assertTrue("shader" in error_msg or "sh_" in error_msg)

        # Test invalid animcurve name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_curve", "animcurve")
        error_msg = str(cm.exception).lower()
        self.assertTrue("animcurve" in error_msg or "curve_" in error_msg or "ac_" in error_msg)

        # Test invalid sound name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_sound", "sound")
        error_msg = str(cm.exception).lower()
        self.assertTrue("sound" in error_msg or "snd_" in error_msg or "sfx_" in error_msg)

        # Test invalid path name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_path", "path")
        error_msg = str(cm.exception).lower()
        self.assertTrue("path" in error_msg or "pth_" in error_msg)

        # Test invalid tileset name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_tileset", "tileset")
        error_msg = str(cm.exception).lower()
        self.assertTrue("tileset" in error_msg or "ts_" in error_msg or "tile_" in error_msg)

        # Test invalid timeline name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_timeline", "timeline")
        error_msg = str(cm.exception).lower()
        self.assertTrue("timeline" in error_msg or "tl_" in error_msg)

        # Test invalid sequence name
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid_sequence", "sequence")
        error_msg = str(cm.exception).lower()
        self.assertTrue("sequence" in error_msg or "seq_" in error_msg)

        # Test invalid note name (with special chars)
        with self.assertRaises(ValueError) as cm:
            validate_name("invalid@note!", "note")
        error_msg = str(cm.exception).lower()
        self.assertTrue("note" in error_msg)

    def test_update_yyp_file_save_error(self):
        """Test update_yyp_file when save fails."""
        from unittest.mock import patch

        yyp_path = self.project_root / "test_project.yyp"
        with yyp_path.open("w", encoding="utf-8") as f:
            json.dump({"resources": []}, f)

        with (
            patch("gms_helpers.utils.find_yyp_file", return_value=yyp_path),
            patch("gms_helpers.utils.save_json", side_effect=Exception("Save failed")),
        ):
            resource_entry = {"id": {"name": "test", "path": "test.yy"}}
            result = update_yyp_file(resource_entry)

            self.assertFalse(result)

    def test_dedupe_resources_with_no_name(self):
        """Test dedupe_resources with resource missing name field."""
        from gms_helpers.utils import dedupe_resources

        # Test with resource that has no name (will be skipped)
        yyp_data = {
            "resources": [
                {"id": {}},  # Missing name
                {"id": {"name": "valid_resource", "path": "path.yy"}},
            ]
        }

        modified_data, removed_count, report = dedupe_resources(yyp_data, interactive=False)

        # Should handle gracefully - no duplicates to remove
        self.assertEqual(removed_count, 0)
        self.assertEqual(len(modified_data["resources"]), 2)


class TestChangedUtilityContracts(TestUtilsComprehensive):
    def test_dedupe_keeps_the_chosen_entry_and_groups_names_case_insensitively(self):
        yyp_data = {
            "resources": [
                {"id": {"name": "o_player", "path": "objects/o_player/o_player.yy"}},
                {"id": {"name": "other", "path": "scripts/other/other.yy"}},
                {"id": {"name": "O_Player", "path": "objects/O_Player/O_Player.yy"}},
            ]
        }
        with patch("builtins.input", return_value="1"):
            result, removed, _report = dedupe_resources(yyp_data, interactive=True)
        self.assertEqual(removed, 1)
        self.assertEqual(
            [entry["id"]["path"] for entry in result["resources"]],
            ["scripts/other/other.yy", "objects/O_Player/O_Player.yy"],
        )

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_atomic_write_keeps_the_replaced_files_permissions(self):
        from gms_helpers.utils import atomic_write_text

        target = self.project_root / "shared.txt"
        target.write_text("old")
        target.chmod(0o644)
        atomic_write_text(target, "new")
        self.assertEqual(target.read_text(), "new")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        fresh = self.project_root / "fresh.txt"
        atomic_write_text(fresh, "x")
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o666 & ~umask)

    def test_remove_folder_refuses_subfolders_and_unreadable_assets(self):
        (self.project_root / "game.yyp").write_text(
            json.dumps(
                {
                    "Folders": [
                        {"folderPath": "folders/A.yy", "name": "A"},
                        {"folderPath": "folders/A/B.yy", "name": "B"},
                    ],
                    "resources": [{"id": {"name": "broken", "path": "scripts/broken/broken.yy"}}],
                }
            )
        )
        (self.project_root / "scripts" / "broken").mkdir()
        (self.project_root / "scripts" / "broken" / "broken.yy").write_text("not json")
        original_cwd = os.getcwd()
        try:
            os.chdir(self.project_root)
            ok, message, _assets = remove_folder_from_yyp("folders/A.yy")
            self.assertFalse(ok)
            self.assertIn("folders/A/B.yy", message)
            self.assertIn("could not be read", message)
            ok, message, _assets = remove_folder_from_yyp("folders/A.yy", force=True)
            self.assertTrue(ok)
            self.assertEqual(load_json(Path("game.yyp"))["Folders"], [])
        finally:
            os.chdir(original_cwd)

    def test_resource_names_with_surrounding_whitespace_are_refused(self):
        from gms_helpers.path_safety import validate_resource_name

        self.assertEqual(validate_resource_name("My Note", "note"), "My Note")
        with self.assertRaisesRegex(ValidationError, "whitespace"):
            validate_resource_name("My Note ", "note")
