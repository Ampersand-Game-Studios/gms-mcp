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
    assert read == ["game.yyp"]
    read.clear()
    _write(project / "sprites/spr_1/spr_1.yy", _asset("sprites", "spr_1", "GMSprite", frames=[], layers=[], width=9))
    assert validate_project_after_mutation(project).errors == []
    assert sorted(read) == ["game.yyp", "spr_1.yy"]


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
