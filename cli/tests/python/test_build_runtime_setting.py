"""``build.runtime`` in .gms-mcp.json picks the compiler wherever the caller names none."""

import json
from pathlib import Path

import pytest

from gms_helpers.exceptions import GMSError
from gms_helpers.runner_support.targets import project_runtime
from gms_helpers.snapshot_build import Toolchain, igor_command


@pytest.fixture
def native_project(tmp_path):
    (tmp_path / "game.yyp").write_text("{}", encoding="utf-8")
    (tmp_path / ".gms-mcp.json").write_text(json.dumps({"build": {"runtime": "YYC"}}), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("target", ["macOS", "Windows", "Linux"])
def test_native_targets_use_the_projects_compiler_unless_one_is_named(native_project, target):
    assert project_runtime(native_project, target) == "YYC"
    assert project_runtime(native_project, target, "VM") == "VM"


def test_web_exports_and_isolated_mac_runs_never_inherit_the_native_compiler(native_project):
    assert project_runtime(native_project, "HTML5") == "VM"
    assert project_runtime(native_project, "GX.games") == "VM"
    assert project_runtime(native_project, "macOS", launch=True) == "VM"
    assert project_runtime(native_project, "Windows", launch=True) == "YYC"


def test_a_project_without_the_setting_builds_with_vm(tmp_path):
    (tmp_path / "game.yyp").write_text("{}", encoding="utf-8")
    assert project_runtime(tmp_path, "macOS") == "VM"


def test_an_unknown_compiler_is_refused(native_project):
    (native_project / ".gms-mcp.json").write_text(json.dumps({"build": {"runtime": "fast"}}), encoding="utf-8")
    with pytest.raises((GMSError, ValueError), match="VM or YYC"):
        project_runtime(native_project, "macOS")


@pytest.mark.parametrize(
    ("platform", "runtime", "named"), [("Mac", "YYC", True), ("Mac", "VM", False), ("Windows", "VM", True)]
)
def test_a_native_mac_package_names_its_destination(tmp_path, platform, runtime, named):
    tools = Toolchain(
        igor=Path("Igor"),
        runtime_path=Path("runtime"),
        runtime_version="1",
        license_file=tmp_path / "licence.plist",
        prefabs_path=None,
    )
    output = tmp_path / "out" / "build.zip"
    command = igor_command(
        tools,
        tmp_path / "game.yyp",
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
        output_file=output,
        platform=platform,
        runtime=runtime,
    )
    assert (f"--tf={output}" in command) is named
