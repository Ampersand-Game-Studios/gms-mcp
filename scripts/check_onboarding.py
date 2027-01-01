"""Exercise the installed wheel over stdio with each workspace format and client handshake.

The SDK drives the protocol. This does not certify the vendor applications.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sysconfig
import tempfile
import tomllib

from mcp import Client, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.utils import load_json_loose
from gms_mcp.server.results import unwrap_call_tool_result

CLIENTS = {
    "codex": (".codex/config.toml", "codex-mcp-client"),
    "cursor": (".cursor/mcp.json", "Cursor"),
    "claude-code": (".mcp.json", "claude-code"),
}


async def exercise(root: Path, client: str, *, edit: bool, home: Path) -> None:
    executable = Path(sysconfig.get_path("scripts")) / ("gms-mcp.exe" if os.name == "nt" else "gms-mcp")
    isolated = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "GMS_MCP_TELEMETRY": "off",
        "PYTHONPATH": "",
        "GMS_MCP_DISABLE_UPDATE_CHECK": "1",
    }
    output = subprocess.check_output(
        [str(executable), "setup", client, *(["--edit"] if edit else [])],
        cwd=root,
        env={**os.environ, **isolated},
        text=True,
        timeout=45,
    )
    match = re.search(r'setup_code="([^"]+)"', output)
    assert match, output
    code = match[1]
    config_path, implementation = CLIENTS[client]
    text = (root / config_path).read_text(encoding="utf-8")
    entry = (tomllib.loads(text)["mcp_servers"] if client == "codex" else json.loads(text)["mcpServers"])["gms"]
    env = entry["env"]
    if client == "claude-code":
        env["GM_PROJECT_ROOT"] = env["GM_PROJECT_ROOT"].replace("${CLAUDE_PROJECT_DIR:-.}", ".")
    params = StdioServerParameters(
        command=entry["command"], args=entry["args"], cwd=entry.get("cwd", str(root)), env={**isolated, **env}
    )
    async with Client(
        stdio_client(params),
        client_info=types.Implementation(name=implementation, version="test"),
        mode="legacy" if client == "cursor" else "auto",
    ) as session:

        async def call(tool, **arguments):
            result = unwrap_call_tool_result(await session.call_tool(tool, arguments))
            assert result["ok"], (client, tool, result)
            return result

        tools = {tool.name for tool in (await session.list_tools()).tools}
        assert {"gm_project_info", "gm_capabilities", "gm_read_asset"} <= tools
        for tool in ("gm_create_script", "gm_safe_delete"):
            assert (tool in tools) == edit, (client, tool)
        info = await call("gm_project_info", setup_code=code)
        assert info["project"] == "practice"
        assert info["setup"] == {"client": client, "ok": True, "access": "edit" if edit else "read"}
        assert (await call("gm_capabilities"))["enabled_toolsets"] == (["core", "assets"] if edit else ["core"])
        if not edit:
            return
        name = "scr_setup_" + code.split(".")[2]
        assert name in output
        await call("gm_create_script", name=name, parent_path="folders/Scripts.yy")
        asset = await call("gm_read_asset", asset_identifier=name, include_code=True)
        assert asset["folder"] == "folders/Scripts.yy" and name in asset["code_files"][0]["code"]
        target = root / "scripts" / name / f"{name}.gml"
        args = {"asset_type": "script", "asset_name": name}
        preview = await call("gm_safe_delete", **args, dry_run=True)
        assert not preview["deleted"] and not preview["dependency_count"] and target.is_file()
        assert (await call("gm_safe_delete", **args, dry_run=False))["deleted"]
        assert not target.parent.exists()

    env.update(GMS_MCP_TOOLSETS="core,assets,events,rooms,changes,gml", GMS_MCP_POST_MUTATION_VERIFY="off")
    params.env = {**isolated, **env}
    await check_changes(root, client, implementation, params)


def game_files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".gms_mcp" not in path.parts
    }


async def check_changes(root: Path, client: str, implementation: str, params: StdioServerParameters) -> None:
    def connect():
        return Client(
            stdio_client(params),
            client_info=types.Implementation(name=implementation, version="test"),
            mode="legacy" if client == "cursor" else "auto",
        )

    async def change(session, action, *, ok=True, **arguments):
        result = unwrap_call_tool_result(await session.call_tool("gm_change_" + action, arguments))
        assert result["ok"] == ok, (client, action, result)
        return result

    steps = [
        {
            "tool": "gm_create_script",
            "arguments": {"name": "scr_change_math", "code": "function demo_speed() { return 1; }"},
        },
        {"tool": "gm_create_object", "arguments": {"name": "o_change_demo"}},
        {
            "tool": "gm_event_add",
            "arguments": {"object": "o_change_demo", "event": "step", "template": "var _speed = demo_speed();"},
        },
        {
            "tool": "gm_room_instance_add",
            "arguments": {"object_name": "o_change_demo", "room_name": "r_mcp_smoke", "x": 32, "y": 32},
        },
    ]
    original = game_files(root)
    async with connect() as session:
        tools = await change(session, "tools", query="gm_event_add")
        assert "event" in tools["tools"][0]["required"]
        preview = await change(session, "preview", steps=steps)
        assert game_files(root) == original
        key = preview["change_id"]
        await change(session, "apply", change_id=key)
        applied = game_files(root)
        assert b"o_change_demo" in applied["rooms/r_mcp_smoke/r_mcp_smoke.yy"]
        event = "objects/o_change_demo/Step_0.gml"
        assert b"_speed" in applied[event]
        rendered = await session.call_tool("gm_room_preview", {"room_name": "r_mcp_smoke"})
        assert unwrap_call_tool_result(rendered)["instances"] == 1
        assert any(c.type == "image" and c.mime_type == "image/png" for c in rendered.content)
        assert game_files(root) == applied
    async with connect() as session:
        entries = (await change(session, "history"))["changes"]
        assert len(entries) == 1 and entries[0]["change_id"] == key
        (root / event).write_bytes(b"// manual work")
        conflict = await change(session, "undo", ok=False, change_id=key)
        assert event in conflict["conflicts"] and game_files(root) == {**applied, event: b"// manual work"}
        (root / event).write_bytes(applied[event])
        await change(session, "undo", change_id=key)
        assert game_files(root) == original
        await change(session, "redo", change_id=key)
        assert game_files(root) == applied
        graph = unwrap_call_tool_result(await session.call_tool("gm_gml_call_graph", {"symbol_name": "demo_speed"}))
        assert graph["edges"][0]["caller"] == event
        rename = await change(
            session,
            "preview",
            steps=[
                {
                    "tool": "gm_gml_rename_symbol",
                    "arguments": {"symbol_name": "demo_speed", "new_name": "demo_start_speed"},
                }
            ],
        )
        await change(session, "apply", change_id=rename["change_id"])
        assert b"demo_start_speed()" in (root / event).read_bytes()
        await change(session, "undo", change_id=rename["change_id"])
        assert game_files(root) == applied
        await change(session, "undo", change_id=key)
        assert game_files(root) == original
    print(f"{client} reversible edits passed preview, apply, reconnect, conflict, undo and redo", flush=True)


async def main() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        for client in CLIENTS:
            home = Path(temporary) / client / "home"
            home.mkdir(parents=True)
            root = home.parent / "Game One"
            yyp = create_synthetic_project(root, project_name="practice", ide_version="2024.14.3.217")
            project = json.loads(yyp.read_text(encoding="utf-8"))
            project["Folders"].append(
                {**project["Folders"][0], "%Name": "Scripts", "name": "Scripts", "folderPath": "folders/Scripts.yy"}
            )
            yyp.write_text(json.dumps(project, indent=2) + "\n", encoding="utf-8")
            for edit in (False, True, False):
                async with asyncio.timeout(180):
                    await exercise(root, client, edit=edit, home=home)
                assert load_json_loose(yyp) == project, f"{client} changed project metadata"
            print(f"{client} configuration passed read, edit, preview, undo and read-only reconnect")


if __name__ == "__main__":
    asyncio.run(main())
