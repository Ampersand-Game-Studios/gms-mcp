"""
JSON Validation - Check JSON files for syntax issues (non-destructive)
"""

import os
import re
import glob
from pathlib import Path
from typing import List, Tuple

from ..path_safety import is_hidden, project_files
from ..utils import json_problem, json_problems
from .path_utils import is_options_path


def validate_file(file_path: str, project_root: str = ".") -> Tuple[bool, str]:
    """
    Validate JSON syntax in a file without modifying it.

    Returns:
        (is_valid, message) - whether file has valid JSON and status message
    """
    try:
        # Skip options files - they have special format
        if is_options_path(file_path, project_root):
            return True, "Skipped (options file)"

        problem = json_problem(file_path)
        return (True, "Valid JSON") if problem is None else (False, f"Invalid JSON: {problem}")

    except Exception as e:
        return False, f"Error reading file: {e}"


def validate_project_json(project_root: str = ".") -> List[Tuple[str, bool, str]]:
    """
    Validate JSON syntax in all project files without modifying them.

    Returns:
        List of (file_path, is_valid, message) tuples
    """
    results: List[Tuple[str, bool, str]] = []
    prefix = "" if Path(project_root) == Path(".") else os.path.join(str(Path(project_root)), "")
    # Find all .yy files and the main .yyp file
    yy_files = [
        relative
        for relative in project_files(Path(project_root), (".yy",), skip=is_hidden)
        if not relative.rsplit("/", 1)[-1].startswith(".")
    ]

    # Add .yyp file
    yyp_pattern = str(Path(project_root) / "*.yyp")
    yyp_files = glob.glob(yyp_pattern)

    problems = json_problems(project_root, [relative for relative in yy_files if not is_options_path(relative)])
    for relative in yy_files:
        file_path = prefix + relative.replace("/", os.sep)
        if is_options_path(relative):
            results.append((file_path, True, "Skipped (options file)"))
            continue
        problem = problems.get(relative)
        results.append(
            (file_path, True, "Valid JSON") if problem is None else (file_path, False, f"Invalid JSON: {problem}")
        )

    for file_path in yyp_files:
        results.append((file_path, *validate_file(file_path, project_root)))

    return results


def print_json_validation_report(results: List[Tuple[str, bool, str]]):
    """Print a formatted report of JSON validation results."""
    valid_files = [r for r in results if r[1]]
    invalid_files = [r for r in results if not r[1]]

    print(f"\n[SCAN] JSON Validation Report")
    print(f"   Valid: {len(valid_files)} file(s)")
    print(f"   Invalid: {len(invalid_files)} file(s)")
    print("-" * 50)

    if invalid_files:
        print(f"\n[ERROR] INVALID FILES:")
        for file_path, _, message in invalid_files:
            print(f"  [ERROR] {file_path}: {message}")

    if valid_files and len(valid_files) <= 10:  # Don't spam with too many valid files
        print(f"\n[OK] VALID FILES:")
        for file_path, _, message in valid_files:
            print(f"  [OK] {file_path}: {message}")
    elif len(valid_files) > 10:
        print(f"\n[OK] VALID FILES: {len(valid_files)} files (not shown)")

    if invalid_files:
        print(f"\n[INFO] Fix syntax errors in the invalid files listed above")
    else:
        print(f"\n[OK] All JSON files have valid syntax!")
