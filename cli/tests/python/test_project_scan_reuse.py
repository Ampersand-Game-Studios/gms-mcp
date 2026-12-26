"""What one call learned about a project is reused only while the project is unchanged."""

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from gms_helpers import introspection, path_safety, project_validation, utils
from gms_helpers.bounded_regex import search_file_lines
from gms_helpers.exceptions import ValidationError
from gms_helpers.gml_index import GMLScanner
from gms_helpers.maintenance.audit.reference_collector import ReferenceCollector
from gms_helpers.path_safety import assert_project_tree_contained, identity_is_settled, project_files
from gms_helpers.project_validation import validate_project_after_mutation
from gms_helpers.transactions import _refreshed_state, _snapshot_state
from gms_helpers.utils import strip_trailing_commas

HOUR_NS = 3_600_000_000_000


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def _asset(kind: str, name: str, resource_type: str, **extra) -> dict:
    parent = {"name": "Game", "path": "folders/Game.yy"}
    return {"resourceType": resource_type, "name": name, "%Name": name, "parent": parent, **extra}


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "game"
    resources = []
    for index in range(3):
        name = f"o_{index}"
        sprite = {"name": f"spr_{index}", "path": f"sprites/spr_{index}/spr_{index}.yy"}
        _write(root / f"objects/{name}/{name}.yy", _asset("objects", name, "GMObject", eventList=[], spriteId=sprite))
        _write(root / sprite["path"], _asset("sprites", sprite["name"], "GMSprite", frames=[], layers=[]))
        resources += [{"id": {"name": name, "path": f"objects/{name}/{name}.yy"}}, {"id": sprite}]
    folder = {"name": "Game", "folderPath": "folders/Game.yy", "resourceType": "GMFolder"}
    _write(root / "game.yyp", {"resources": resources, "Folders": [folder], "resourceType": "GMProject"})
    return root.resolve()


@pytest.fixture
def settled(monkeypatch):
    """Let files written by the test count as old, so that what was read of them is kept."""
    now = time.time_ns
    monkeypatch.setattr(path_safety.time, "time_ns", lambda: now() + HOUR_NS)


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


def test_a_server_starts_before_listing_a_project_and_still_refuses_an_unsafe_one(project, tmp_path, monkeypatch):
    from gms_mcp.server.project import ProjectAccessError, ProjectAccessPolicy

    outside = tmp_path / "outside.gml"
    outside.write_text("secret")
    try:
        (project / "objects/o_0/Step_0.gml").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Cannot create symlink: {exc}")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(project))

    policy = ProjectAccessPolicy.from_server_environment()
    policy.list_ahead()
    for reading in (True, False):
        with pytest.raises(ProjectAccessError):
            policy.authorize(".", reading=reading)

    (project / "objects/o_0/Step_0.gml").unlink()
    assert policy.authorize(".") == project


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_reading_check_lists_only_changed_directories(project, settled, monkeypatch):
    assert_project_tree_contained(project, reading=True)
    listed = []
    scandir = os.scandir
    monkeypatch.setattr(path_safety.os, "scandir", lambda path: listed.append(os.fspath(path)) or scandir(path))
    assert_project_tree_contained(project, reading=True)
    assert listed == []

    _write(project / "objects/o_1/Create_0.gml", "x = 1;")
    assert_project_tree_contained(project, reading=True)
    assert [Path(path).name for path in listed] == ["o_1"]


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_a_writer_sees_a_second_name_given_from_outside(project, tmp_path, settled):
    """That changes no directory of the project, so only looking at the file itself shows it."""
    assert_project_tree_contained(project)
    os.link(project / "objects/o_1/o_1.yy", tmp_path / "outside.yy")
    assert_project_tree_contained(project, reading=True)
    with pytest.raises(ValidationError):
        assert_project_tree_contained(project)
    (tmp_path / "outside.yy").unlink()
    assert_project_tree_contained(project)


def test_known_listings_give_the_same_files_and_snapshot(project, settled):
    _write(project / "output/ignored.yy", "{}")
    _write(project / "objects/output/kept.yy", "{}")
    _write(project / ".gms_mcp/runtime.json", "{}")
    try:
        (project / "objects/inner").symlink_to(project / "objects/o_1")
        (project / "objects/also.yy").symlink_to(project / "objects/o_1/o_1.yy")
    except OSError:
        pass

    def answers():
        return (
            _snapshot_state(project),
            project_files(project, (".yy",)),
            project_files(project, (".yy",), below="objects", skip=lambda name, _at_root: name == "o_2"),
            project_files(project, skip=lambda name, at_root: at_root and name == "objects"),
        )

    path_safety._TREE_SCANS.clear()
    fresh = answers()
    assert "objects/output/kept.yy" in fresh[0] and "output/ignored.yy" not in fresh[0]
    assert_project_tree_contained(project)
    assert answers() == fresh
    _write(project / "objects/o_1/new/added.yy", "{}")
    (project / "objects/o_2/o_2.yy").unlink()
    known = answers()
    path_safety._TREE_SCANS.clear()
    assert known == answers() != fresh


@pytest.mark.parametrize("reading", [True, False])
def test_a_link_added_after_the_first_check_is_refused(project, tmp_path, settled, reading):
    outside = tmp_path / "outside"
    _write(outside / "secret.txt", "secret")
    assert_project_tree_contained(project, reading=reading)
    link = project / "objects/o_1/link"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("cannot create links here")
    with pytest.raises(ValidationError):
        assert_project_tree_contained(project, reading=reading)
    link.unlink()
    assert_project_tree_contained(project, reading=reading)

    os.link(outside / "secret.txt", project / "objects/o_1/second_name.txt")
    with pytest.raises(ValidationError):
        assert_project_tree_contained(project, reading=reading)


@pytest.mark.parametrize("reading", [True, False])
def test_a_known_link_is_followed_again_on_every_check(project, tmp_path, settled, reading):
    """Moving what a link points at changes nothing in the project's own directories."""
    link = project / "objects/link"
    hop = tmp_path / "hop"
    try:
        hop.symlink_to(project / "objects/o_1")
        link.symlink_to(hop)
    except OSError:
        pytest.skip("cannot create links here")
    assert_project_tree_contained(project, reading=reading)
    hop.unlink()
    (tmp_path / "elsewhere").mkdir()
    hop.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValidationError):
        assert_project_tree_contained(project, reading=reading)


def test_a_removed_directory_does_not_disturb_the_next_check(project, settled):
    assert_project_tree_contained(project, reading=True)
    shutil.rmtree(project / "objects/o_1")
    assert_project_tree_contained(project, reading=True)


def test_an_identity_counts_only_once_the_clock_has_moved_on():
    now = time.time_ns()
    fine = (1, 2, 3, now - 500_000_123, now - 500_000_123)
    assert identity_is_settled(fine)
    assert not identity_is_settled((1, 2, 3, now, now))
    whole_seconds = (now // 1_000_000_000 - 1) * 1_000_000_000
    assert not identity_is_settled((1, 2, 3, whole_seconds, whole_seconds))
    assert not identity_is_settled((1, 2, 3, now + HOUR_NS, now + HOUR_NS))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _errors_warm_and_cold(project: Path) -> list[str]:
    warm = validate_project_after_mutation(project)
    project_validation._REMEMBERED.clear()
    cold = validate_project_after_mutation(project)
    assert (warm.errors, warm.warnings) == (cold.errors, cold.warnings)
    return warm.errors


def test_validation_reads_only_what_changed(project, settled, monkeypatch):
    assert validate_project_after_mutation(project).errors == []
    read = []
    load = project_validation.load_json_loose
    monkeypatch.setattr(
        project_validation, "load_json_loose", lambda path, **kwargs: read.append(path.name) or load(path, **kwargs)
    )
    assert validate_project_after_mutation(project).errors == []
    assert read == []
    _write(project / "sprites/spr_1/spr_1.yy", _asset("sprites", "spr_1", "GMSprite", frames=[], layers=[], width=9))
    assert validate_project_after_mutation(project).errors == []
    assert read == ["spr_1.yy"]


def test_an_unchanged_asset_is_checked_again_when_what_it_uses_changes(project, settled):
    """The object's own file never changes here; only the things its findings rest on do."""
    assert _errors_warm_and_cold(project) == []

    sprite = project / "sprites/spr_1/spr_1.yy"
    original = sprite.read_text(encoding="utf-8")
    _write(sprite, _asset("sprites", "spr_1", "GMSound"))
    assert any("o_1.yy.spriteId: wrong target type GMSound" in error for error in _errors_warm_and_cold(project))
    _write(sprite, original)
    assert _errors_warm_and_cold(project) == []

    _write(project / "objects/o_2/Create_0.gml", "x = 1;")
    assert any("orphaned event file: Create_0.gml" in error for error in _errors_warm_and_cold(project))
    (project / "objects/o_2/Create_0.gml").unlink()
    assert _errors_warm_and_cold(project) == []

    data = json.loads((project / "game.yyp").read_text(encoding="utf-8"))
    data["Folders"] = []
    _write(project / "game.yyp", data)
    assert sum("missing or mismatched parent folder" in error for error in _errors_warm_and_cold(project)) == 6


def test_a_file_changed_a_moment_ago_is_read_again(project, monkeypatch):
    """Its timestamps cannot yet tell it from a second change made right after."""
    monkeypatch.setattr(project_validation, "identity_is_settled", lambda _identity: False)
    validate_project_after_mutation(project)
    assert project_validation._REMEMBERED[os.fspath(project)] == {}


# ---------------------------------------------------------------------------
# Smaller pieces
# ---------------------------------------------------------------------------


def test_project_file_is_parsed_once_until_it_changes(project, settled, monkeypatch):
    parsed = []
    load = utils.load_json_loose
    monkeypatch.setattr(utils, "load_json_loose", lambda path: parsed.append(path) or load(path))
    introspection._safe_load_yyp(project)
    introspection._safe_load_yyp(project)
    assert len(parsed) == 1
    _write(project / "game.yyp", {"resources": [], "Folders": []})
    assert introspection._safe_load_yyp(project)[1] == {"resources": [], "Folders": []}


def test_refreshing_named_paths_equals_a_new_snapshot(project):
    before = _snapshot_state(project)
    _write(project / "objects/o_1/new/deep.gml", "x")
    (project / "sprites/spr_0/spr_0.yy").unlink()
    _write(project / ".gms_mcp/verification_state.json", "{}")
    _write(project / ".gms_mcp/other.json", "{}")
    changed = [
        "objects/o_1/new/deep.gml",
        "sprites/spr_0/spr_0.yy",
        ".gms_mcp/verification_state.json",
        ".gms_mcp/other.json",
    ]
    assert _refreshed_state(project, before, changed) == _snapshot_state(project)


@pytest.mark.parametrize(
    "text",
    [
        '{"a": "x,}", "b": [1, 2,], }',
        r'{"a": "quote \",}", "b": "\\",}',
        r'{"a": ",]\\", "b": [",",],}',
        '{"a": "line,\\n}",\n  "b": {"c": 1,\n },\n}',
    ],
)
def test_trailing_commas_inside_strings_are_kept(text):
    data = json.loads(strip_trailing_commas(text))
    kept = [value for value in (data["a"], *data["b"]) if isinstance(value, str) and "," in value]
    assert all(value in text.encode().decode("unicode_escape") for value in kept)
    assert "," in data["a"]


def test_file_search_reports_the_line_numbers_of_every_file(tmp_path):
    _write(tmp_path / "a.gml", "one\r\ntwo needle\n\nneedle again")
    _write(tmp_path / "b.gml", "nothing")
    _write(tmp_path / "c.gml", "NEEDLE")
    paths = [os.fspath(tmp_path / name) for name in ("a.gml", "b.gml", "missing.gml", "c.gml")]
    found = search_file_lines("needle", paths, literal=True, flags=0, max_matches=10, timeout=10)
    assert "two needle" in json.dumps(found) and "needle again" in json.dumps(found)
    assert "NEEDLE" not in json.dumps(found)


def test_project_files_are_listed_in_path_order_without_entering_links(tmp_path):
    for name in ("b/z.yy", "b-1/a.yy", "a.yy", "b/a/q.yy", "skip/no.yy", "b/other.txt"):
        _write(tmp_path / name, "{}")
    try:
        (tmp_path / "linked").symlink_to(tmp_path / "b")
    except OSError:
        pass
    found = project_files(tmp_path, (".yy",), skip=lambda name, at_root: at_root and name == "skip")
    assert found == [path.relative_to(tmp_path).as_posix() for path in sorted(map(tmp_path.joinpath, found))]
    assert found == ["a.yy", "b/a/q.yy", "b/z.yy", "b-1/a.yy"]


@pytest.mark.parametrize(
    "source, masked",
    [
        ('a = "x // y"; // c', 'a = "      ";     '),
        ("a /* b\nc */ d", "a     \n     d"),
        ('  #region one "two\nb', "                  \nb"),
        ('x #region "s" // t', 'x #region " "     '),
        ('@"a\\" + b', '@"  " + b'),
        ('"open\nnext', '"    \nnext'),
        ("'a\\'b' c", "'    ' c"),
        ("/* never closed\nx", "               \n "),
    ],
)
def test_masking_keeps_every_offset(source, masked):
    assert GMLScanner.mask_comments_and_strings(source) == masked


def test_file_memory_asks_again_only_after_a_change(tmp_path, settled):
    asked = []
    memory = path_safety.FileMemory(lambda path: asked.append(path) or Path(path).read_text(encoding="utf-8"))
    target = tmp_path / "a.txt"
    target.write_text("one", encoding="utf-8")
    assert [memory(target), memory(target)] == ["one", "one"] and len(asked) == 1
    before = target.stat().st_mtime_ns
    target.write_text("two", encoding="utf-8")
    # Both writes can fall within one step of a coarse clock; the next test covers that case.
    os.utime(target, ns=(before + 1_000_000_000, before + 1_000_000_000))
    assert memory(target) == "two"
    target.unlink()
    with pytest.raises(FileNotFoundError):
        memory(target)


def test_file_memory_keeps_nothing_about_a_file_changed_a_moment_ago(tmp_path, monkeypatch):
    monkeypatch.setattr(path_safety, "identity_is_settled", lambda _identity: False)
    asked = []
    memory = path_safety.FileMemory(asked.append)
    target = tmp_path / "a.txt"
    target.write_text("one", encoding="utf-8")
    memory(target), memory(target)
    assert len(asked) == 2


def test_new_asset_is_judged_by_what_it_refers_to(project):
    """A fault elsewhere in the project is not the new asset's; one in its own sprite is."""
    check = project_validation.validate_asset_metadata_references
    _write(project / "objects/o_2/o_2.yy", "{ broken")
    _write(project / "sprites/spr_1/spr_1.yy", _asset("sprites", "another_name", "GMSprite", frames=[], layers=[]))

    def new_object(sprite: str) -> dict:
        reference = {"name": sprite, "path": f"sprites/{sprite}/{sprite}.yy"}
        return _asset("objects", "o_new", "GMObject", eventList=[], spriteId=reference)

    check(project, "objects/o_new/o_new.yy", new_object("spr_0"))
    with pytest.raises(ValidationError):
        check(project, "objects/o_new/o_new.yy", new_object("spr_1"))
    with pytest.raises(ValidationError):
        check(project, "objects/o_new/o_new.yy", new_object("spr_missing"))


@pytest.mark.parametrize(
    "value",
    [
        "objects/o_0/o_0.yy",
        "${project_dir}/objects/o_0/o_0.yy",
        "objects\\o_0\\o_0.yy",
        "objects/o_0/o_0.yy.bak",
        "xobjects/o_0/o_0.yy",
        {"resourceType": "GMObjectProperty", "value": "o_0"},
        {"resourceType": "GMObjectProperty", "value": "global.o_0"},
        {"resourceType": "GMObjectProperty", "value": "objects/o_0/o_0.yy"},
        {"resourceType": "Other", "value": "objects/o_0/o_0.yy"},
    ],
)
def test_whether_a_file_refers_to_a_resource_agrees_with_counting(tmp_path, value):
    from gms_helpers.reference_scanner import count_json_resource_references, file_refers_to_resource

    data = {"resourceType": "GMObject", "properties": [value]}
    _write(tmp_path / "x.yy", data)
    counted = count_json_resource_references(data, "objects/o_0/o_0.yy", "o_0")
    assert file_refers_to_resource(tmp_path / "x.yy", "objects/o_0/o_0.yy", "o_0") is (counted > 0)


@pytest.mark.parametrize("content", ["o_a snd_x O_B", "FOO_o_a o_ no_a", "ünï o_a O_É", 'object_get_name("o c")'])
def test_names_found_in_code_are_those_the_patterns_find(content):
    import re

    from gms_helpers.maintenance.static_search import _WORD, _finder, _get_default_patterns

    for patterns in _get_default_patterns().values():
        for pattern in patterns:
            expected = {m[0] if isinstance(m, tuple) else m for m in re.findall(pattern, content, re.IGNORECASE)}
            found = set(_finder(pattern)(content, content.lower(), lambda: set(_WORD.findall(content))))
            assert found == expected


@pytest.mark.parametrize("start", ["home", "above home"])
def test_a_home_folder_is_never_walked(tmp_path, monkeypatch, start):
    home = tmp_path / "people" / "me"
    (home / "Library").mkdir(parents=True)
    (home / "Library" / "private.yy").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    folder = home if start == "home" else home.parent

    def no_listing(directory):
        raise AssertionError(f"listed {directory}")

    monkeypatch.setattr(path_safety.os, "scandir", no_listing)
    monkeypatch.setattr(Path, "glob", lambda *_args, **_options: iter(()))
    for walk in (project_files, assert_project_tree_contained, path_safety.keep_project_listing):
        with pytest.raises(ValidationError, match="home folder"):
            walk(folder)
    ReferenceCollector(str(folder))


def test_a_project_kept_in_the_home_folder_itself_still_works(project, monkeypatch):
    monkeypatch.setenv("HOME", str(project))
    monkeypatch.setenv("USERPROFILE", str(project))
    assert assert_project_tree_contained(project) == project.resolve()
    assert project_files(project, (".yyp",))


# ---------------------------------------------------------------------------
# One look per call
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_one_call_looks_at_the_folders_once_until_it_is_told_to_look_again(project, settled, monkeypatch):
    passes = []
    look_at = path_safety._current_view

    def counted(root, seen):
        look = path_safety._LOOK.get()
        if look is None or os.fspath(root) not in look.views:
            passes.append(root)
        return look_at(root, seen)

    monkeypatch.setattr(path_safety, "_current_view", counted)
    with path_safety.one_look():
        assert_project_tree_contained(project, reading=True)
        before = project_files(project, (".yy",))
        project_files(project, below="objects")
        assert len(passes) == 1
        _write(project / "objects/o_new/o_new.yy", {})
        path_safety.look_again()
        assert sorted({*project_files(project, (".yy",))} - {*before}) == ["objects/o_new/o_new.yy"]
        assert len(passes) == 2


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_another_process_lists_only_the_folders_this_one_listed_again(project, settled, monkeypatch):
    root_text = os.fspath(project)
    ours, theirs = {}, {}
    follows = None

    def ask_here():
        monkeypatch.setattr(path_safety, "_TREE_SCANS", ours)
        with path_safety.one_look():
            assert_project_tree_contained(project, reading=True)
            return path_safety.listing_to_follow(project, follows), project_files(project)

    def answer_there(told):
        monkeypatch.setattr(path_safety, "_TREE_SCANS", theirs)
        with path_safety.one_look():
            path_safety.follow_listing(project, told)
            return project_files(project)

    monkeypatch.setattr(path_safety, "_tree_scan", lambda root: path_safety._TREE_SCANS.setdefault(root, _TreeScan()))
    from gms_helpers.path_safety import _TreeScan

    told, files = ask_here()
    assert answer_there(told) == files
    follows = theirs[root_text].follows
    changes = [
        lambda: _write(project / "scripts/scr_a/scr_a.gml", "a = 1;"),
        lambda: shutil.rmtree(project / "objects/o_1"),
        lambda: (project / "objects/o_2").rename(project / "objects/o_moved"),
        lambda: None,
    ]
    for change in changes:
        change()
        told, files = ask_here()
        assert files == project_files_from_disk(project)
        assert "relisted" in told
        assert answer_there(told) == files
        follows = theirs[root_text].follows


def project_files_from_disk(project: Path) -> list[str]:
    found = [path.relative_to(project).as_posix() for path in project.rglob("*") if path.is_file()]
    return sorted(found, key=lambda relative: relative.split("/"))


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
def test_a_plain_path_is_one_that_resolving_leaves_as_it_is(project, tmp_path, settled):
    (tmp_path / "outside").mkdir()
    (project / "linked").symlink_to(tmp_path / "outside")
    spellings = ["objects/o_0/o_0.yy", "objects/none/x.yy", "a b/c.yy", "linked", "linked/x.yy"]
    odd = ["../x", "objects/../x", "./x", "/x", "a//b", "a\\b", "C:/x", "", " x", "x ", "objects/.."]
    for checked in (False, True):
        if checked:
            (project / "linked").unlink()
            (project / "linked").symlink_to(project / "objects")
            assert_project_tree_contained(project, reading=True)
        plain = path_safety.PlainPaths(project)
        for spelling in [*spellings, *odd]:
            resolves_to_itself = os.path.realpath(project / spelling) == f"{project}/{spelling}"
            assert plain.holds(spelling) is (spelling in spellings and resolves_to_itself), spelling


# ---------------------------------------------------------------------------
# What is remembered of each file
# ---------------------------------------------------------------------------


def test_project_check_reports_each_change_made_since_the_last_one(project, settled):
    from gms_helpers.yyp_registry import check_registry

    def kinds():
        return sorted((item["kind"], item["target"]) for item in check_registry(project)["problems"])

    assert kinds() == [] == kinds()
    _write(project / "sprites/spr_1/spr_1.yy", _asset("sprites", "spr_other", "GMSprite"))
    _write(project / "sprites/spr_2/spr_2.yy", "{broken")
    _write(project / "scripts/scr_a/scr_a.yy", _asset("scripts", "scr_a", "GMScript"))
    (project / "objects/o_0/o_0.yy").unlink()
    assert kinds() == [
        ("invalid_json", "sprites/spr_2/spr_2.yy"),
        ("missing_on_disk", "objects/o_0/o_0.yy"),
        ("name_mismatch", "sprites/spr_1/spr_1.yy"),
        ("unregistered_on_disk", "scripts/scr_a/scr_a.yy"),
    ]


def test_event_sync_notices_code_added_and_removed_beside_an_object(project, settled):
    from gms_helpers.maintenance.event_sync import sync_all_object_events

    def found():
        stats = sync_all_object_events(str(project), dry_run=True)
        return stats["objects_processed"], stats["orphaned_found"], stats["missing_found"]

    assert found() == (3, 0, 0) == found()
    _write(project / "objects/o_1/Create_0.gml", "")
    event = {"$GMEvent": "v1", "resourceType": "GMEvent", "resourceVersion": "2.0", "eventType": 3, "eventNum": 0}
    _write(project / "objects/o_2/o_2.yy", _asset("objects", "o_2", "GMObject", eventList=[event]))
    assert found() == (3, 1, 1)


def test_rename_scan_refuses_code_and_data_it_cannot_read(project, settled):
    from gms_helpers.reference_scanner import preflight_asset_rename

    def preflight():
        paths = {"old_path": "sprites/spr_0/spr_0.yy", "new_path": "sprites/spr_new/spr_new.yy"}
        preflight_asset_rename(project, "spr_0", "spr_new", "sprite", **paths)

    preflight()
    (project / "scripts/scr_a").mkdir(parents=True)
    (project / "scripts/scr_a/scr_a.gml").write_bytes(b"x = 1; // \xff")
    with pytest.raises(ValidationError, match="not valid UTF-8"):
        preflight()
    _write(project / "scripts/scr_a/scr_a.gml", "x = 1;")
    preflight()
    _write(project / "sprites/spr_2/spr_2.yy", "{broken")
    with pytest.raises(ValidationError, match="repair it before renaming"):
        preflight()


def test_a_collision_event_that_only_names_the_object_still_stops_its_rename(project, settled):
    from gms_helpers.reference_scanner import preflight_asset_rename

    event = {"eventType": 4, "eventNum": 0, "collisionObjectId": {"name": "o_0", "path": "objects/other/o_0.yy"}}
    _write(project / "objects/o_1/o_1.yy", _asset("objects", "o_1", "GMObject", eventList=[event]))
    with pytest.raises(ValidationError, match="partial/corrupt reference"):
        preflight_asset_rename(
            project, "o_0", "o_new", "object", old_path="objects/o_0/o_0.yy", new_path="objects/o_new/o_new.yy"
        )


def test_texture_group_members_follow_the_asset_files(project, settled):
    from gms_helpers.texture_group.scan import texture_group_members

    def members():
        return [member["name"] for member in texture_group_members(project, "ui")["members"]]

    group = {"name": "ui", "path": "texturegroups/ui"}
    assert members() == [] == members()
    _write(project / "sprites/spr_1/spr_1.yy", _asset("sprites", "spr_1", "GMSprite", textureGroupId=group))
    assert members() == ["spr_1"]


def test_leaving_out_names_that_share_too_few_letters_never_hides_a_similar_one():
    import difflib
    import random
    from collections import Counter

    from gms_helpers.gml_docs.search import _may_be_similar

    choose = random.Random(3)
    for _ in range(4000):
        query, name = ("".join(choose.choices("abc_", k=choose.randint(1, 9))) for _ in range(2))
        if difflib.SequenceMatcher(None, query, name).ratio() > 0.6:
            assert _may_be_similar(Counter(query), len(query), name)


def test_project_files_never_follows_escaping_or_linked_below_directories(project, tmp_path, settled):
    outside = tmp_path / "outside"
    _write(outside / "secret.gml", "// secret")
    scripts = project / "scripts"
    _write(scripts / "ok.gml", "// ok")

    # Uncached symlinked `below` directory pointing outside the project
    linked = project / "linked_scripts"
    try:
        linked.symlink_to(outside)
    except OSError:
        pytest.skip("cannot create links here")
    path_safety._TREE_SCANS.clear()
    assert project_files(project, (".gml",), below="linked_scripts") == []
    assert project_files(project, (".gml",), below="../outside") == []
    linked.unlink()

    # Cached `below` directory replaced by an escaping symlink after scan is primed
    path_safety.keep_project_listing(project)
    assert project_files(project, (".gml",), below="scripts") == ["scripts/ok.gml"]
    shutil.rmtree(scripts)
    scripts.symlink_to(outside)
    assert project_files(project, (".gml",), below="scripts") == []


def test_project_files_and_entries_exclude_escaping_and_retargeted_file_symlinks(project, tmp_path, settled):
    outside = tmp_path / "outside"
    _write(outside / "secret.gml", "// secret")
    scripts = project / "scripts"
    _write(scripts / "ok.gml", "// ok")

    # Uncached escaping file symlink
    escape_link = scripts / "escape.gml"
    try:
        escape_link.symlink_to(outside / "secret.gml")
    except OSError:
        pytest.skip("cannot create links here")
    path_safety._TREE_SCANS.clear()
    assert project_files(project, (".gml",)) == ["scripts/ok.gml"]
    escape_link.unlink()

    # Cached symlink whose intermediate hop is retargeted outside the project
    hop = tmp_path / "hop.gml"
    hop.symlink_to(scripts / "ok.gml")
    chained = scripts / "chained.gml"
    chained.symlink_to(hop)
    path_safety.keep_project_listing(project)
    assert project_files(project, (".gml",)) == ["scripts/chained.gml", "scripts/ok.gml"]

    hop.unlink()
    hop.symlink_to(outside / "secret.gml")
    assert project_files(project, (".gml",)) == ["scripts/ok.gml"]

    # project_tree_entries also invalidates cache when a cached link retargets outside
    hop.unlink()
    hop.symlink_to(scripts / "ok.gml")
    path_safety.keep_project_listing(project)
    hop.unlink()
    hop.symlink_to(outside / "secret.gml")
    assert path_safety.project_tree_entries(project) is None


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_a_link_retargeted_outside_within_one_look_is_not_returned(project, tmp_path, settled):
    outside = tmp_path / "outside"
    _write(outside / "secret.gml", "// secret")
    scripts = project / "scripts"
    _write(scripts / "ok.gml", "// ok")
    hop = tmp_path / "hop.gml"
    hop.symlink_to(scripts / "ok.gml")
    (scripts / "chained.gml").symlink_to(hop)
    with path_safety.one_look():
        assert_project_tree_contained(project, reading=True)
        assert "scripts/chained.gml" in project_files(project, (".gml",), below="scripts")
        hop.unlink()
        hop.symlink_to(outside / "secret.gml")
        assert project_files(project, (".gml",), below="scripts") == ["scripts/ok.gml"]
        with pytest.raises(ValidationError):
            assert_project_tree_contained(project, reading=True)


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", int)() == 0, reason="needs a folder that cannot be listed"
)
def test_a_link_in_a_folder_that_cannot_be_listed_is_not_taken_for_a_plain_path(project, tmp_path, settled):
    outside = tmp_path / "outside"
    _write(outside / "o_hidden.yy", {"name": "outside"})
    hidden = project / "objects/o_hidden"
    hidden.mkdir()
    (hidden / "o_hidden.yy").symlink_to(outside / "o_hidden.yy")
    hidden.chmod(0o111)
    try:
        path_safety.keep_project_listing(project)
        plain = path_safety.PlainPaths(project)
        assert plain.holds("objects/o_0/o_0.yy")
        assert not plain.holds("objects/o_hidden/o_hidden.yy")
    finally:
        hidden.chmod(0o755)


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_a_project_that_was_away_for_a_moment_is_looked_at_again(project, tmp_path, settled):
    path_safety.keep_project_listing(project)
    before = project_files(project)
    away = tmp_path / "away"
    project.rename(away)
    seen = path_safety._TREE_SCANS[os.fspath(project)]
    path_safety._current_view(project, seen)
    away.rename(project)
    assert project_files(project) == before
    (project / "objects/escape").symlink_to(tmp_path)
    with pytest.raises(ValidationError):
        assert_project_tree_contained(project, reading=True)


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_a_folder_missed_for_a_moment_is_found_though_nothing_around_it_changed(project, settled, monkeypatch):
    path_safety.keep_project_listing(project)
    before = project_files(project)
    missing, lstat = os.fspath(project / "objects"), os.lstat

    def without_objects(path, *args, **kwargs):
        if os.fspath(path).startswith(missing):
            raise FileNotFoundError(path)
        return lstat(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "lstat", without_objects)
        assert path_safety.current_project_view(project) is not None
    assert project_files(project) == before


@pytest.mark.skipif(os.name == "nt", reason="the shortcut is off on Windows")
def test_a_check_already_made_in_this_look_still_follows_the_links_again(project, tmp_path, settled):
    hop = tmp_path / "hop.gml"
    hop.symlink_to(project / "game.yyp")
    (project / "linked.yyp.bak").symlink_to(hop)
    with path_safety.one_look():
        assert_project_tree_contained(project, reading=True)
        hop.unlink()
        hop.symlink_to(tmp_path)
        with pytest.raises(ValidationError):
            assert_project_tree_contained(project, reading=True)


def test_event_sync_never_adds_an_event_the_object_already_has(project, settled, monkeypatch):
    from gms_helpers.maintenance import event_sync

    folder = project / "objects/o_0"
    _write(folder / "Create_0.gml", "// create")
    assert event_sync.fix_orphaned_gml_files(str(folder), dry_run=False) == (1, 1)
    load = event_sync.load_json_loose

    def refused(*_args, **_kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(event_sync, "load_json_loose", refused)
    event_sync.scan_object_events(str(folder))
    monkeypatch.setattr(event_sync, "load_json_loose", load)
    assert event_sync.scan_object_events(str(folder)) == ({"Create_0.gml"}, {"Create_0.gml"})

    # The object could not be read when it was scanned, and can be when it is changed.
    monkeypatch.setattr(event_sync, "_event_references", lambda _path: (frozenset(), ()))
    assert event_sync.fix_orphaned_gml_files(str(folder), dry_run=False)[1] == 0
    assert len(load(folder / "o_0.yy")["eventList"]) == 1


def test_a_reader_does_not_wait_on_a_lock_outside_the_project(project, tmp_path):
    from gms_mcp import gamemaker_mcp_server as server

    arguments = {"project_root": str(project)}
    lock = project / ".gms_mcp/locks/project-mutation.lock"
    _write(lock, "")
    assert server._project_read_lock_path("gm_list_assets", arguments) == lock
    outside = tmp_path / "state"
    (project / ".gms_mcp").rename(outside)
    try:
        (project / ".gms_mcp").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create links here")
    assert server._project_read_lock_path("gm_list_assets", arguments) is None
