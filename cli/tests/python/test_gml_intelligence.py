"""Exercise GML refactors over MCP, including the real transaction and history code."""

import asyncio
from pathlib import Path

import pytest

from gms_helpers.gml_index import intelligence
from gms_helpers.synthetic_project import create_synthetic_project
from gms_mcp.gamemaker_mcp_server import build_server
from gms_mcp.server.results import unwrap_call_tool_result

MATH = "scripts/scr_math/scr_math.gml"
REWARD = "scripts/scr_reward/scr_reward.gml"
CREATE = "objects/o_demo/Create_0.gml"
STEP = "objects/o_demo/Step_0.gml"
RENAME = {"symbol_name": "calc_points", "new_name": "award_points"}


@pytest.fixture
def game(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "Game One"
    create_synthetic_project(root, project_name="practice", ide_version="2024.14.3.217")
    monkeypatch.setenv("GM_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "gml,changes")
    monkeypatch.setenv("GMS_MCP_POST_MUTATION_VERIFY", "off")
    return root


def call(server, name, /, ok=True, **args):
    raw = asyncio.run(server.call_tool("gm_" + name, args))
    result = unwrap_call_tool_result(raw)
    assert result["ok"] is ok, result
    return result


def put(root, name, code):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode())
    return path


def sources(root: Path):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*.gml")}


def setup_game(server):
    call(server, "create_script", name="scr_math", code="function calc_points(_n) { return _n + 1; }")
    call(server, "create_script", name="scr_reward", code="function reward() { return calc_points(3); }")
    call(server, "create_object", name="o_demo", create_code="points = calc_points(2);")
    call(server, "event_add", object="o_demo", event="step", template="points = calc_points(points);")


def refactor(server, game):
    before = sources(game)
    steps = [
        {"tool": "gm_gml_rename_symbol", "arguments": RENAME},
        {
            "tool": "gm_gml_edit_function",
            "arguments": {
                "action": "replace",
                "function_name": "award_points",
                "code": "function award_points(_n) { return _n + 2; }",
            },
        },
    ]
    preview = call(server, "change_preview", steps=steps)
    assert sources(game) == before
    key = preview["change_id"]
    call(server, "change_apply", change_id=key)
    after = sources(game)
    assert {f for f in before if before[f] != after[f]} == {MATH, REWARD, CREATE, STEP}
    for f in (MATH, REWARD, CREATE, STEP):
        assert b"award_points(" in after[f] and b"calc_points" not in after[f]
    assert b"_n + 2" in after[MATH]
    note = put(game, "scripts/scr_notes/scr_notes.gml", "// unrelated work")
    server = build_server()
    call(server, "change_undo", change_id=key)
    assert sources(game) == {**before, "scripts/scr_notes/scr_notes.gml": b"// unrelated work"}
    call(server, "change_redo", change_id=key)
    assert note.read_bytes() == b"// unrelated work"
    call(server, "change_undo", change_id=key)
    assert all((game / p).read_bytes() == data for p, data in before.items())


def test_refactor(game, monkeypatch):
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "assets,events")
    setup_game(build_server())
    monkeypatch.setenv("GMS_MCP_TOOLSETS", "gml,changes")
    refactor(build_server(), game)


def test_graph(game):
    put(game, MATH, "function calc_points() { return reward(); }")
    put(game, REWARD, "function reward(){ return calc_points(); }")
    put(game, STEP, "reward(); obj.reward(); // reward()")
    server = build_server()
    graph = call(server, "gml_call_graph", symbol_name=STEP, direction="callees", depth=8)
    assert [(e["caller"], e["callee"], e["depth"]) for e in graph["edges"]] == [
        (STEP, "reward", 1),
        ("reward", "calc_points", 2),
        ("calc_points", "reward", 3),
    ]
    page = call(server, "gml_call_graph", symbol_name="calc_points", direction="callers", depth=2, limit=1)
    assert page["next_offset"] == 1 and page["count"] == 3
    for args in ({"depth": 9}, {"offset": -1}, {"limit": 501}):
        call(server, "gml_call_graph", symbol_name="reward", ok=False, **args)
    call(server, "gml_call_graph", symbol_name="missing", ok=False)


def test_spans_and_history(game):
    code = 'function Child(_a, _b = max(1, 2)) : Parent(_a) constructor {\r\n    static act = function() { return "}"; }; /* } */\r\n}'
    path = put(game, MATH, "\ufeff// prefix\r\n" + code + "\r\n// suffix")
    server = build_server()
    args = {"file_path": MATH, "function_name": "Child", "line": 2}
    data = call(server, "gml_read_function", **args)
    assert data["code"] == code and data["constructor"] and data["end_line"] == 4 and len(data["parameters"]) == 2
    assert call(server, "gml_read_function", function_name="act")["code"].startswith("function()")
    call(server, "gml_edit_function", action="remove", function_name="act", ok=False)
    new = code.replace("max", "min")
    edit = dict(**args, action="replace", code=new.replace("\r\n", "\n"), expected_sha256=data["sha256"])
    original = path.read_bytes()
    assert call(server, "gml_edit_function", **edit)["dry_run"]
    assert path.read_bytes() == original
    call(server, "gml_edit_function", **edit, dry_run=False)
    assert path.read_bytes() == original.replace(b"max", b"min")
    call(server, "gml_edit_function", **edit, dry_run=False, ok=False)
    key = call(server, "change_history")["changes"][0]["change_id"]
    call(server, "change_undo", change_id=key)
    assert path.read_bytes() == original
    add = dict(action="insert", function_name="spare", file_path=MATH)
    for invalid in (
        "function other_fn() {}",
        "function spare() {",
        "function spare() {} show_debug_message(1);",
        "function spare(,) {}",
    ):
        call(server, "gml_edit_function", **add, code=invalid, ok=False)
    call(server, "gml_edit_function", **add, code="function spare() {}", dry_run=False)
    assert path.read_bytes().endswith(b"\r\nfunction spare() {}\r\n")
    call(server, "gml_edit_function", action="remove", function_name="spare", dry_run=False)
    assert b"spare" not in path.read_bytes()


def test_rename_scopes(game):
    path = put(
        game,
        MATH,
        """function calc_points(_v) { return _v; }
function wrapper(calc_points) { return calc_points(2); }
function local_call(){ var foo = max(1, 2), calc_points = foo; return calc_points(); }
function holder() { static calc_points = function() { return 3; }; return calc_points(); }
""",
    )
    event = put(
        game,
        CREATE,
        """// calc_points()
/* calc_points */ var _text = @"calc_points";
var _obj = { calc_points: calc_points }; _obj.calc_points();
var _v = calc_points(2);""",
    )
    server = build_server()
    original = sources(game)
    assert call(server, "gml_rename_symbol", **RENAME)["occurrences"] == 3
    assert sources(game) == original
    call(server, "gml_edit_function", action="remove", function_name="calc_points", file_path=MATH, line=1, ok=False)
    call(server, "gml_rename_symbol", **RENAME, dry_run=False)
    assert path.read_bytes() == original[MATH].replace(b"calc_points", b"award_points", 1)
    assert event.read_bytes() == original[CREATE].replace(b": calc_points", b": award_points").replace(
        b"= calc_points", b"= award_points"
    )


def test_diagnostics(game):
    put(game, MATH, "enum State { Idle, Run }\nfunction calc_points(_a, _b=1) { return _a; }\nfunction spare() {}")
    put(game, STEP, "calc_points(); missing_fn(); var _v = State.Walk; if (true) {")
    server = build_server()
    hints = call(server, "gml_analyze")["issues"]
    assert {i["kind"] for i in hints} == {
        "missing_closer",
        "unresolved_call",
        "unknown_enum_value",
        "possibly_unused",
        "possible_missing_argument",
    }
    assert call(server, "gml_analyze", file_path=MATH)["issues"][0]["symbol"] == "spare"
    put(game, CREATE, "function spare() {}")
    assert sum(i["kind"] == "duplicate_definition" for i in call(server, "gml_analyze")["issues"]) == 2
    call(server, "gml_read_function", function_name="spare", ok=False)
    call(server, "gml_rename_symbol", symbol_name="spare", new_name="extra_fn", ok=False)
    call(server, "gml_read_function", function_name="spare", file_path="../outside.gml", ok=False)


def test_globals(game):
    path = put(game, MATH, "#macro MAX_POINTS 42\nenum State { Idle, Run = Idle + 1 }\nglobalvar player_points;")
    event = put(game, STEP, "player_points = global.player_points + MAX_POINTS; state_now = State.Idle; obj.Idle = 0;")
    server = build_server()
    for name, new in [
        ("State.Idle", "Waiting"),
        ("State", "PlayerState"),
        ("MAX_POINTS", "POINT_CAP"),
        ("player_points", "total_points"),
    ]:
        call(server, "gml_rename_symbol", symbol_name=name, new_name=new, dry_run=False)
    assert (
        event.read_text()
        == "total_points = global.total_points + POINT_CAP; state_now = PlayerState.Waiting; obj.Idle = 0;"
    )
    assert "Waiting, Run = Waiting" in path.read_text()


def test_new_caller_conflicts(game):
    put(game, MATH, "function calc_points() {}")
    server = build_server()
    key = call(server, "change_preview", steps=[{"tool": "gm_gml_rename_symbol", "arguments": RENAME}])["change_id"]
    put(game, STEP, "calc_points();")
    assert STEP in call(server, "change_apply", change_id=key, ok=False)["conflicts"]
    call(server, "gml_rename_symbol", **RENAME, dry_run=False)
    key = call(server, "change_history")["changes"][0]["change_id"]
    put(game, CREATE, "award_points();")
    assert CREATE in call(server, "change_undo", change_id=key, ok=False)["conflicts"]


def test_refusals(game):
    put(game, MATH, "function calc_points() {}")
    server = build_server()
    for name in ("calc_points", "return", "r_mcp_smoke", "bad-id"):
        call(server, "gml_rename_symbol", symbol_name="calc_points", new_name=name, ok=False)
    for unsafe in (
        'var _s = $"value {calc_points()}";',
        "var award_points; calc_points();",
        "calc_points = 1;",
        "award_points();",
        "/*",
        "calc_points(]",
    ):
        put(game, STEP, unsafe)
        before = sources(game)
        call(server, "gml_rename_symbol", **RENAME, dry_run=False, ok=False)
        assert sources(game) == before


def test_rollback(game, monkeypatch):
    put(game, MATH, "function calc_points() {}")
    put(game, STEP, "calc_points();")
    before = sources(game)
    write = intelligence.atomic_write_bytes
    calls = []

    def fail(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise ValueError("second write failed")
        write(path, data)

    monkeypatch.setattr(intelligence, "atomic_write_bytes", fail)
    call(build_server(), "gml_rename_symbol", **RENAME, dry_run=False, ok=False)
    assert len(calls) == 2 and sources(game) == before


def test_policies(game, monkeypatch):
    path = put(game, MATH, "function calc_points() {}")
    server = build_server()
    assert {spec["tool"] for spec in call(server, "change_tools", query="gm_gml")["tools"]} == {
        "gm_gml_edit_function",
        "gm_gml_rename_symbol",
    }
    monkeypatch.setenv("GMS_MCP_REQUIRE_DRY_RUN", "1")
    assert call(server, "gml_rename_symbol", **RENAME)["dry_run"]
    call(server, "gml_rename_symbol", **RENAME, dry_run=False, ok=False)
    call(server, "gml_edit_function", action="remove", function_name="calc_points", dry_run=False, ok=False)
    assert path.read_text() == "function calc_points() {}"


def test_methods_and_extensions(game):
    put(
        game,
        MATH,
        "function calc_points() { return 1; }\nfunction holder() { static calc_points = function(){ return unrelated(); }; }",
    )
    server = build_server()
    assert call(server, "gml_call_graph", symbol_name="calc_points")["edges"] == []
    put(game, STEP, "calc_points += 1;")
    call(server, "gml_rename_symbol", **RENAME, ok=False)
    put(game, STEP, "// calc_points")
    put(game, "extensions/example/foreign.gml", "calc_points();")
    assert "extension" in call(server, "gml_rename_symbol", **RENAME, ok=False)["error"]


def test_nested_and_templated_uses(game):
    server = build_server()
    put(game, MATH, "function outer() { function inner() {return 1;} return inner(); }")
    call(server, "gml_edit_function", action="remove", function_name="inner", ok=False)
    put(game, STEP, 'var _s = $"value {outer()}";')
    call(server, "gml_edit_function", action="remove", function_name="outer", ok=False)
    call(server, "gml_rename_symbol", symbol_name="outer", new_name="award_points", ok=False)
