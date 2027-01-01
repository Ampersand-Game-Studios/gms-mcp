#!/usr/bin/env python3
"""Deterministic MCP smoke runner for all registered gm_* tools.

This runner:
- discovers tools from MCPServer `list_tools()`
- executes each tool in an isolated copy of a generated minimal fixture
- applies per-tool preconditions for tools with required args/state
- writes a deterministic JSON report

Default fixture:
  build/mcp-smoke/base-project (generated automatically)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
DEFAULT_BASE_PROJECT = REPO_ROOT / "build" / "mcp-smoke" / "base-project"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from gms_helpers.asset_types import ObjectAsset, RoomAsset, ScriptAsset, SpriteAsset
from gms_helpers.bridge_server import get_bridge_server, stop_bridge_server
from gms_helpers.synthetic_project import create_synthetic_project
from gms_helpers.operation_policy import operation_succeeded
from gms_helpers.utils import load_json_loose, update_yyp_file
from gms_mcp.gamemaker_mcp_server import build_server
from gms_mcp.server.results import unwrap_call_tool_result


def _sanitize_tool_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", name)


def _is_ok(result: Any) -> bool:
    return operation_succeeded(result)


_SECRET_FIELD = re.compile(
    r"authorization|cookie|password|passwd|secret|token|credential|api[_-]?key|access[_-]?key|private[_-]?key", re.I
)
_SECRET_KEYWORD = r"(?:password|passwd|secret|token|credential|api[_-]?key|access[_-]?key|private[_-]?key)"
_SECRET_ASSIGNMENT = re.compile(
    rf"(?i)(?<![\w-])((?:(?!{_SECRET_KEYWORD})[\w-])*+{_SECRET_KEYWORD}[\w-]*+"
    r"[\"']?(?:\s*+[:=]\s*+|\s++))(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_DIAGNOSTIC_KEYS = frozenset(
    {"error", "errors", "message", "reason", "cause", "exception", "stderr", "stdout", "traceback"}
)
_DIAGNOSTIC_LIMIT = 12000


def _redact_diagnostic_text(value: str) -> str:
    value = re.sub(
        r"(?im)(\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*:\s*)[^\r\n]+", r"\1[REDACTED]", value
    )
    value = _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", value)
    value = re.sub(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1[REDACTED]@", value, flags=re.I)
    return re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", "[REDACTED]", value, flags=re.S)


def _safe_report_value(value: Any) -> Any:
    """Retain useful report structure, never publish secret fields or stream credentials."""
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _SECRET_FIELD.search(str(key)) else _safe_report_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        sanitized = []
        redact_next = False
        for item in value:
            sanitized.append("[REDACTED]" if redact_next else _safe_report_value(item))
            redact_next = (
                isinstance(item, str) and item.startswith("--") and "=" not in item and bool(_SECRET_FIELD.search(item))
            )
        return sanitized
    return _redact_diagnostic_text(value) if isinstance(value, str) else value


def _error_text(result: Any) -> str:
    """Keep nested typed causes and both worker streams instead of only the first error."""
    diagnostics: list[str] = []
    seen: set[str] = set()

    def collect(value: Any, *, label: str = "", depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(value, str) and value.strip():
            text = _redact_diagnostic_text(value.strip())
            if text not in seen:
                seen.add(text)
                diagnostics.append(f"{label}: {text}" if label else text)
        elif isinstance(value, dict):
            for key, item in value.items():
                if _SECRET_FIELD.search(str(key)):
                    continue
                if key in _DIAGNOSTIC_KEYS:
                    collect(item, label=str(key), depth=depth + 1)
                elif isinstance(item, dict):
                    collect(item, depth=depth + 1)
                elif isinstance(item, (list, tuple)):
                    for nested in item:
                        if isinstance(nested, (dict, list, tuple)):
                            collect(nested, depth=depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item, label=label, depth=depth + 1)

    collect(result)
    text = "\n".join(diagnostics) or "Operation failed (no diagnostic text returned)."
    if len(text) > _DIAGNOSTIC_LIMIT:
        marker = "\n[diagnostics truncated]\n"
        keep = (_DIAGNOSTIC_LIMIT - len(marker)) // 2
        text = text[:keep] + marker + text[-keep:]
    return text


def _write_minimal_png(path: Path) -> None:
    """Write a valid 1x1 RGBA PNG."""
    path.write_bytes(
        bytes.fromhex(
            "89504E470D0A1A0A"
            "0000000D49484452000000010000000108060000001F15C489"
            "0000000D49444154789C6360606060000000050001A5F64540"
            "0000000049454E44AE426082"
        )
    )


class FakeBridgeClient:
    """Small fake game client used to validate gm_run_logs/gm_run_command."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root).resolve()
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.server = None

    def start(self) -> None:
        stop_bridge_server(str(self.project_root))
        self.server = get_bridge_server(str(self.project_root), create=True)
        if not self.server:
            raise RuntimeError("Failed to create bridge server")
        if not self.server.start():
            raise RuntimeError("Failed to start bridge server")

        port = self.server.port
        self.thread = threading.Thread(
            target=self._client_loop,
            args=(port,),
            daemon=True,
            name="fake-bridge-client",
        )
        self.thread.start()

        deadline = time.time() + 8.0
        while time.time() < deadline:
            if self.server.is_connected and self.server.get_log_count() > 0:
                return
            time.sleep(0.1)
        raise RuntimeError("Fake bridge client did not connect in time")

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.5)
        stop_bridge_server(str(self.project_root))

    def _client_loop(self, port: int) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline and not self.stop_event.is_set():
                try:
                    sock.connect(("127.0.0.1", port))
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                return

            sock.settimeout(0.2)
            last_log = 0.0
            log_index = 0
            buffer = ""

            while not self.stop_event.is_set():
                now = time.time()
                if now - last_log >= 0.2:
                    log_index += 1
                    line = f"LOG:{int(now * 1000)}|fake-log-{log_index}\n"
                    try:
                        sock.sendall(line.encode("utf-8"))
                    except OSError:
                        break
                    last_log = now

                try:
                    data = sock.recv(4096)
                    if not data:
                        break
                    buffer += data.decode("utf-8", "replace").replace("\x00", "")
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip().replace("\x00", "")
                        if not line:
                            continue
                        if line.startswith("CMD:"):
                            payload = line[4:]
                            if "|" in payload:
                                cmd_id, _ = payload.split("|", 1)
                            else:
                                cmd_id = payload
                            response = f"RSP:{cmd_id}|pong\n"
                            sock.sendall(response.encode("utf-8"))
                except socket.timeout:
                    continue
                except OSError:
                    break
        finally:
            try:
                sock.close()
            except OSError:
                pass


@dataclass
class ToolRunRecord:
    tool: str
    workspace: str
    ok: bool
    args: Dict[str, Any]
    elapsed_seconds: float
    result: Any = None
    error: Optional[str] = None


def create_minimal_base_project(project_root: Path) -> None:
    """Create a deterministic, GameMaker-loadable project for portable MCP smoke runs."""
    create_synthetic_project(
        project_root,
        project_name="mcp_smoke",
        ide_version="2024.14.3.217",
    )


def should_initialize_minimal_base(base_project: Path, explicitly_requested: bool) -> bool:
    """Auto-create only the disposable default path unless replacement was explicit."""
    return explicitly_requested or base_project.resolve() == DEFAULT_BASE_PROJECT.resolve()


class MCPToolSmokeRunner:
    def __init__(
        self,
        base_project: Path,
        work_root: Path,
        output_path: Path,
        *,
        include_tools: Optional[List[str]] = None,
        exclude_tools: Optional[List[str]] = None,
        keep_workdirs: bool = False,
        fail_fast: bool = False,
        init_minimal_base: bool = False,
    ) -> None:
        self.base_project = Path(base_project).resolve()
        self.work_root = Path(work_root).resolve()
        self.output_path = Path(output_path).resolve()
        self.include_tools = include_tools or []
        self.exclude_tools = set(exclude_tools or [])
        self.keep_workdirs = keep_workdirs
        self.fail_fast = fail_fast
        self.init_minimal_base = init_minimal_base

        self.mcp = None
        self.tools: List[str] = []
        self.tool_schemas: Dict[str, Dict[str, Any]] = {}
        self.records: List[ToolRunRecord] = []

        self.create_tool_defaults: Dict[str, Dict[str, Any]] = {
            "gm_create_animcurve": {"name": "curve_tool_smoke", "skip_maintenance": True},
            "gm_create_folder": {
                "name": "SmokeFolder",
                "path": "folders/SmokeFolder.yy",
                "skip_maintenance": True,
            },
            "gm_create_font": {"name": "fnt_tool_smoke", "skip_maintenance": True},
            "gm_create_note": {"name": "note_tool_smoke", "skip_maintenance": True},
            "gm_create_object": {"name": "o_tool_smoke", "skip_maintenance": True},
            "gm_create_path": {"name": "pth_tool_smoke", "skip_maintenance": True},
            "gm_create_room": {"name": "r_tool_smoke", "skip_maintenance": True},
            "gm_create_script": {"name": "scr_tool_smoke", "skip_maintenance": True},
            "gm_create_sequence": {"name": "seq_tool_smoke", "skip_maintenance": True},
            "gm_create_shader": {"name": "sh_tool_smoke", "skip_maintenance": True},
            "gm_create_sound": {"name": "snd_tool_smoke", "skip_maintenance": True},
            "gm_create_sprite": {"name": "spr_tool_smoke", "frame_count": 1, "skip_maintenance": True},
            "gm_create_tileset": {"name": "ts_tool_smoke", "skip_maintenance": True},
            "gm_create_timeline": {"name": "tl_tool_smoke", "skip_maintenance": True},
        }

        self.scenarios: Dict[str, Callable[[Path], Awaitable[tuple[Dict[str, Any], Any]]]] = {
            **{
                f"gm_gml_{verb}": self._scenario_gml
                for verb in ("read_function", "call_graph", "analyze", "edit_function", "rename_symbol")
            },
            **{f"gm_change_{verb}": self._scenario_change for verb in ("preview", "apply", "undo", "redo")},
            "gm_safe_delete": self._scenario_safe_delete,
            "gm_doc_lookup": self._scenario_doc_lookup,
            "gm_doc_search": self._scenario_doc_search,
            "gm_event_add": self._scenario_event_add,
            "gm_event_duplicate": self._scenario_event_duplicate,
            "gm_event_fix": self._scenario_event_fix,
            "gm_event_list": self._scenario_event_list,
            "gm_event_remove": self._scenario_event_remove,
            "gm_event_validate": self._scenario_event_validate,
            "gm_find_definition": self._scenario_find_definition,
            "gm_find_references": self._scenario_find_references,
            "gm_read_asset": self._scenario_read_asset,
            "gm_room_preview": self._scenario_visual,
            "gm_room_camera_set": self._scenario_visual,
            "gm_room_instance_modify": self._scenario_visual,
            "gm_sprite_origin_set": self._scenario_visual,
            "gm_sprite_mask_set": self._scenario_visual,
            "gm_room_instance_add": self._scenario_room_instance_add,
            "gm_room_instance_list": self._scenario_room_instance_list,
            "gm_room_instance_remove": self._scenario_room_instance_remove,
            "gm_room_layer_add": self._scenario_room_layer_add,
            "gm_room_layer_list": self._scenario_room_layer_list,
            "gm_room_layer_remove": self._scenario_room_layer_remove,
            "gm_room_ops_delete": self._scenario_room_ops_delete,
            "gm_room_ops_duplicate": self._scenario_room_ops_duplicate,
            "gm_room_ops_rename": self._scenario_room_ops_rename,
            "gm_run": self._scenario_run,
            "gm_run_command": self._scenario_run_command,
            "gm_run_logs": self._scenario_run_logs,
            "gm_run_status": self._scenario_run_status,
            "gm_run_stop": self._scenario_run_stop,
            "gm_runtime_pin": self._scenario_runtime_pin,
            "gm_runtime_unpin": self._scenario_runtime_unpin,
            "gm_search_references": self._scenario_search_references,
            "gm_sprite_add_frame": self._scenario_sprite_add_frame,
            "gm_sprite_duplicate_frame": self._scenario_sprite_duplicate_frame,
            "gm_sprite_frame_count": self._scenario_sprite_frame_count,
            "gm_sprite_import_strip": self._scenario_sprite_import_strip,
            "gm_sprite_remove_frame": self._scenario_sprite_remove_frame,
            "gm_texture_group_assign": self._scenario_texture_group_assign,
            "gm_texture_group_create": self._scenario_texture_group_create,
            "gm_texture_group_delete": self._scenario_texture_group_delete,
            "gm_texture_group_members": self._scenario_texture_group_members,
            "gm_texture_group_read": self._scenario_texture_group_read,
            "gm_texture_group_rename": self._scenario_texture_group_rename,
            "gm_texture_group_update": self._scenario_texture_group_update,
            "gm_workflow_duplicate": self._scenario_workflow_duplicate,
            "gm_workflow_rename": self._scenario_workflow_rename,
            "gm_workflow_swap_sprite": self._scenario_workflow_swap_sprite,
            "gm_asset_move": self._scenario_asset_move,
            "gm_audio_group_create": self._scenario_static({"name": "audiogroup_tool_smoke"}),
            "gm_config_add": self._scenario_static({"name": "tool_smoke"}),
            "gm_game_command": self._scenario_game_without_session,
            "gm_game_instances": self._scenario_game_without_session,
            "gm_game_watch": self._scenario_game_without_session,
            "gm_game_profile": self._scenario_game_without_session,
            "gm_game_log": self._scenario_game_without_session,
            "gm_game_screenshot": self._scenario_game_without_session,
            "gm_game_start": self._scenario_game_start,
            "gm_included_file_add": self._scenario_included_file_add,
            "gm_included_file_remove": self._scenario_included_file_remove,
            "gm_live_reload_start": self._scenario_live_reload,
            "gm_live_reload_stop": self._scenario_live_reload,
            "gm_run_log": self._scenario_run_log,
            "gm_test_run": self._scenario_test_run,
            "gm_playtest": self._scenario_playtest,
            "gm_vcs_stage": self._scenario_vcs_stage,
            "gm_yyp_register": self._scenario_yyp_register,
            "gm_yyp_unregister": self._scenario_yyp_unregister,
        }
        self._current_tool = ""

    async def run(self) -> int:
        if self.init_minimal_base:
            create_minimal_base_project(self.base_project)
        if not self.base_project.exists():
            raise FileNotFoundError(f"Base project not found: {self.base_project}")

        os.environ["GM_PROJECT_ROOT"] = str(self.base_project)
        os.environ["PROJECT_ROOT"] = str(self.base_project)

        self.mcp = build_server()
        tool_specs = await self.mcp.list_tools()
        self.tools = sorted(t.name for t in tool_specs)
        self.tool_schemas = {t.name: (t.input_schema or {}) for t in tool_specs}

        selected_tools = self._select_tools(self.tools)
        self._validate_required_tool_coverage(selected_tools)

        if self.work_root.exists():
            shutil.rmtree(self.work_root)
        self.work_root.mkdir(parents=True, exist_ok=True)

        print(f"[INFO] Base project: {self.base_project}")
        print(f"[INFO] Work root: {self.work_root}")
        print(f"[INFO] Tools selected: {len(selected_tools)}")

        for index, tool_name in enumerate(selected_tools, start=1):
            workspace = self._prepare_workspace(tool_name, index)
            # A production MCP server is intentionally pinned to one project
            # for its lifetime. Each isolated smoke workspace therefore gets
            # its own server process-equivalent instance.
            os.environ["GM_PROJECT_ROOT"] = str(workspace)
            os.environ["PROJECT_ROOT"] = str(workspace)
            self.mcp = build_server()
            start = time.perf_counter()
            args: Dict[str, Any] = {}
            result: Any = None
            error: Optional[str] = None
            ok = False

            try:
                self._current_tool = tool_name
                args, result = await self._run_tool(tool_name, workspace)
                ok = _is_ok(result)
                if not ok:
                    error = _error_text(result)
            except Exception as exc:  # noqa: BLE001 - capture for report
                ok = False
                cause = exc.__cause__
                detail = f"{type(exc).__name__}: {exc}"
                if cause is not None:
                    # The SDK wraps tool exceptions; without the cause, CI reports only the tool name.
                    detail += f" (caused by {type(cause).__name__}: {cause})"
                error = _redact_diagnostic_text(detail)
            finally:
                try:
                    await self._best_effort_stop_run(workspace)
                except Exception:
                    pass
                try:
                    stop_bridge_server(str(workspace))
                except Exception:
                    pass

            elapsed = time.perf_counter() - start
            record = ToolRunRecord(
                tool=tool_name,
                workspace=str(workspace),
                ok=ok,
                args=args,
                elapsed_seconds=round(elapsed, 3),
                result=result,
                error=error,
            )
            self.records.append(record)

            state = "PASS" if ok else "FAIL"
            print(f"[{state}] ({index:02d}/{len(selected_tools):02d}) {tool_name}")

            if not self.keep_workdirs:
                shutil.rmtree(workspace, ignore_errors=True)

            if self.fail_fast and not ok:
                break

        self._write_report(selected_tools)
        failed = [r for r in self.records if not r.ok]

        print("\n=== MCP TOOL SMOKE SUMMARY ===")
        print(f"Total tools run: {len(self.records)}")
        print(f"Passed: {len(self.records) - len(failed)}")
        print(f"Failed: {len(failed)}")
        print(f"Report: {self.output_path}")
        if failed:
            print("Failed tools:")
            for row in failed:
                print(f"- {row.tool}: {row.error or _error_text(row.result)}")
        return 1 if failed else 0

    def _select_tools(self, all_tools: List[str]) -> List[str]:
        tools = list(all_tools)
        if self.include_tools:
            include = set(self.include_tools)
            missing = sorted(include - set(tools))
            if missing:
                raise ValueError(
                    "Requested MCP tools are not registered in the active profile: "
                    f"{', '.join(missing)}. Set GMS_MCP_TOOLSETS=all or enable the relevant toolset."
                )
            tools = [t for t in tools if t in include]
        if self.exclude_tools:
            tools = [t for t in tools if t not in self.exclude_tools]
        return tools

    def _prepare_workspace(self, tool_name: str, index: int) -> Path:
        folder_name = f"{index:02d}_{_sanitize_tool_name(tool_name)}"
        workspace = self.work_root / folder_name
        ignore = shutil.ignore_patterns(
            "__pycache__",
            ".gms_mcp",
            ".gml_index_cache.json",
            "mcp_tool_smoke_report.json",
            "*.old.yy",
        )
        shutil.copytree(self.base_project, workspace, ignore=ignore)
        return workspace

    def _schema_required(self, tool_name: str) -> set[str]:
        schema = self.tool_schemas.get(tool_name, {})
        required = schema.get("required", []) if isinstance(schema, dict) else []
        return {r for r in required if isinstance(r, str)}

    def _schema_properties(self, tool_name: str) -> set[str]:
        schema = self.tool_schemas.get(tool_name, {})
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if not isinstance(properties, dict):
            return set()
        return {k for k in properties.keys() if isinstance(k, str)}

    def _with_project(
        self, tool_name: str, project_root: Path, payload: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        args = dict(payload or {})
        if "project_root" in self._schema_properties(tool_name):
            args.setdefault("project_root", str(project_root))
        return args

    def _validate_required_tool_coverage(self, tools: List[str]) -> None:
        handled = set(self.create_tool_defaults) | set(self.scenarios)
        missing: List[str] = []
        for tool in tools:
            required = self._schema_required(tool) - {"project_root"}
            if required and tool not in handled:
                missing.append(f"{tool} (required: {sorted(required)})")
        if missing:
            joined = "\n".join(f"- {entry}" for entry in missing)
            raise RuntimeError(f"Smoke runner missing scenario coverage for required-arg tools:\n{joined}")

    async def _call_tool(self, tool_name: str, args: Dict[str, Any]) -> Any:
        if self.mcp is None:
            raise RuntimeError("Smoke server has not been initialized")
        raw = await self.mcp.call_tool(tool_name, args)
        return unwrap_call_tool_result(raw)

    async def _ensure_ok(self, tool_name: str, args: Dict[str, Any], *, label: str = "") -> Any:
        result = await self._call_tool(tool_name, args)
        if not _is_ok(result):
            prefix = f"{label} " if label else ""
            raise RuntimeError(f"{prefix}{tool_name} failed: {_error_text(result)}")
        return result

    async def _best_effort_stop_run(self, project_root: Path) -> None:
        args = self._with_project("gm_run_stop", project_root, {"quiet": True})
        result = await self._call_tool("gm_run_stop", args)
        if isinstance(result, dict) and result.get("message") == "No game session found":
            return

    async def _run_tool(self, tool_name: str, project_root: Path) -> tuple[Dict[str, Any], Any]:
        if tool_name in self.create_tool_defaults:
            payload = self.create_tool_defaults[tool_name]
            args = self._with_project(tool_name, project_root, payload)
            result = await self._call_tool(tool_name, args)
            return args, result

        scenario = self.scenarios.get(tool_name)
        if scenario:
            return await scenario(project_root)

        args = self._with_project(tool_name, project_root, {})
        result = await self._call_tool(tool_name, args)
        return args, result

    # ------------------------------------------------------------------
    # Generic prep helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _create_fixture_asset(project_root: Path, asset: Any, name: str, **kwargs: Any) -> None:
        """Create isolated scenario state without depending on another MCP toolset."""
        relative_path = asset.create_files(project_root, name, "", **kwargs)
        resource_entry = {"id": {"name": name, "path": relative_path}}
        if not update_yyp_file(resource_entry, project_root=project_root):
            raise RuntimeError(f"Could not register smoke fixture asset: {name}")

    async def _create_script(self, project_root: Path, name: str) -> None:
        self._create_fixture_asset(project_root, ScriptAsset(), name)

    async def _create_object(self, project_root: Path, name: str) -> None:
        self._create_fixture_asset(project_root, ObjectAsset(), name)

    async def _create_room(self, project_root: Path, name: str) -> None:
        self._create_fixture_asset(project_root, RoomAsset(), name, width=640, height=360)

    async def _create_sprite(self, project_root: Path, name: str, frame_count: int = 1) -> None:
        self._create_fixture_asset(project_root, SpriteAsset(), name, frame_count=frame_count)

    async def _create_texture_group(self, project_root: Path, name: str) -> None:
        args = self._with_project(
            "gm_texture_group_create",
            project_root,
            {"name": name, "template": "Default", "dry_run": False},
        )
        await self._ensure_ok("gm_texture_group_create", args, label="precondition")

    # ------------------------------------------------------------------
    # Tool scenarios
    # ------------------------------------------------------------------

    def _scenario_static(self, payload: Dict[str, Any]) -> Callable[[Path], Awaitable[tuple[Dict[str, Any], Any]]]:
        async def scenario(project_root: Path) -> tuple[Dict[str, Any], Any]:
            args = self._with_project(self._current_tool, project_root, dict(payload))
            return args, await self._call_tool(self._current_tool, args)

        return scenario

    @staticmethod
    def _expected_refusal(result: Any, needle: str) -> Any:
        """A tool that correctly explains a missing precondition has behaved as designed."""
        text = json.dumps(result, default=str)
        if needle in text:
            return {"ok": True, "expected_refusal": True, "result": result}
        return result

    @staticmethod
    def _write_hand_made_script(project_root: Path, name: str) -> str:
        folder = project_root / "scripts" / name
        folder.mkdir(parents=True, exist_ok=True)
        yyp_name = next(project_root.glob("*.yyp")).name
        (folder / f"{name}.gml").write_text(f"function {name}() {{}}\n", encoding="utf-8")
        (folder / f"{name}.yy").write_text(
            json.dumps(
                {
                    "$GMScript": "v1",
                    "%Name": name,
                    "isCompatibility": False,
                    "isDnD": False,
                    "name": name,
                    "parent": {"name": Path(yyp_name).stem, "path": yyp_name},
                    "resourceType": "GMScript",
                    "resourceVersion": "2.0",
                }
            ),
            encoding="utf-8",
        )
        return f"scripts/{name}/{name}.yy"

    async def _scenario_gml(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._create_script(project_root, "scr_gml_demo")
        path = project_root / "scripts/scr_gml_demo/scr_gml_demo.gml"
        path.write_text(
            "function demo_calc(_v) { return _v+1; }\nfunction demo_caller() { return demo_calc(2); }\n",
            encoding="utf-8",
        )
        payloads: Dict[str, Dict[str, Any]] = {
            "gm_gml_read_function": {"function_name": "demo_calc"},
            "gm_gml_call_graph": {"symbol_name": "demo_calc"},
            "gm_gml_analyze": {},
            "gm_gml_edit_function": {
                "function_name": "demo_calc",
                "action": "replace",
                "code": "function demo_calc(_v) { return _v+2; }",
                "dry_run": False,
            },
            "gm_gml_rename_symbol": {"symbol_name": "demo_calc", "new_name": "demo_sum", "dry_run": False},
        }
        args = self._with_project(self._current_tool, project_root, payloads[self._current_tool])
        return args, await self._call_tool(self._current_tool, args)

    async def _scenario_change(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        payload: Dict[str, Any] = {"steps": [{"tool": "gm_create_object", "arguments": {"name": "o_change_smoke"}}]}
        for name in ("gm_change_preview", "gm_change_apply", "gm_change_undo", "gm_change_redo"):
            args = self._with_project(name, project_root, payload)
            if self._current_tool == name:
                return args, await self._call_tool(name, args)
            result = await self._ensure_ok(name, args, label="prepare reversible edit")
            payload = {"change_id": result["change_id"]}
        raise AssertionError(self._current_tool)

    async def _scenario_yyp_register(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        path = self._write_hand_made_script(project_root, "scr_hand_made")
        args = self._with_project("gm_yyp_register", project_root, {"asset_paths": [path]})
        return args, await self._call_tool("gm_yyp_register", args)

    async def _scenario_yyp_unregister(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._create_script(project_root, "scr_detach")
        args = self._with_project(
            "gm_yyp_unregister", project_root, {"asset_paths": ["scripts/scr_detach/scr_detach.yy"]}
        )
        return args, await self._call_tool("gm_yyp_unregister", args)

    async def _scenario_asset_move(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._create_script(project_root, "scr_move")
        from gms_helpers.utils import find_yyp, insert_into_folders, load_json_loose, save_json

        yyp_path = find_yyp(project_root)
        data = load_json_loose(yyp_path)
        insert_into_folders(data.setdefault("Folders", []), "Moved", "folders/Moved.yy")
        save_json(data, str(yyp_path))
        args = self._with_project(
            "gm_asset_move",
            project_root,
            {"asset_path": "scripts/scr_move/scr_move.yy", "parent_path": "folders/Moved.yy"},
        )
        return args, await self._call_tool("gm_asset_move", args)

    async def _scenario_included_file_add(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        (project_root / "datafiles").mkdir(exist_ok=True)
        (project_root / "datafiles" / "smoke.json").write_text("{}", encoding="utf-8")
        args = self._with_project("gm_included_file_add", project_root, {"paths": ["datafiles/smoke.json"]})
        return args, await self._call_tool("gm_included_file_add", args)

    async def _scenario_included_file_remove(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._scenario_included_file_add(project_root)
        args = self._with_project("gm_included_file_remove", project_root, {"paths": ["datafiles/smoke.json"]})
        return args, await self._call_tool("gm_included_file_remove", args)

    async def _scenario_vcs_stage(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project("gm_vcs_stage", project_root, {"paths": ["scripts"]})
        result = await self._call_tool("gm_vcs_stage", args)
        # The smoke workspace is either outside git or inside an ignored build directory.
        for refusal in ("not inside a git repository", "ignored by one of your .gitignore"):
            result = self._expected_refusal(result, refusal)
        return args, result

    async def _scenario_run_log(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project("gm_run_log", project_root, {"label": "none"})
        result = await self._call_tool("gm_run_log", args)
        return args, self._expected_refusal(result, "Labels with saved runs")

    async def _scenario_game_without_session(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        payload = {"command": "ping"} if self._current_tool == "gm_game_command" else {}
        if self._current_tool == "gm_game_watch":
            payload = {"variables": ["points"]}
        args = self._with_project(self._current_tool, project_root, payload)
        result = await self._call_tool(self._current_tool, args)
        return args, self._expected_refusal(result, "gm_game_start")

    async def _scenario_live_reload(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project(self._current_tool, project_root, {})
        result = await self._call_tool(self._current_tool, args)
        return args, self._expected_refusal(result, "No live-reload")

    async def _scenario_playtest(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project("gm_playtest", project_root, {})
        result = await self._call_tool("gm_playtest", args)
        return args, self._expected_refusal(result, "Provide exactly one")

    async def _scenario_test_run(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        code = 'function agent_test_step(_frame) { test_check(true, "booted"); test_end(); }'
        args = self._with_project(
            "gm_test_run", project_root, {"test_code": code, "label": "smoke", "timeout_seconds": 90}
        )
        return args, await self._call_tool("gm_test_run", args)

    async def _scenario_game_start(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        # The minimal project has no bridge endpoint: a running, unconnected game is the pass.
        args = self._with_project("gm_game_start", project_root, {"label": "smoke", "connect_timeout_seconds": 5})
        try:
            result = await self._call_tool("gm_game_start", args)
        finally:
            await self._call_tool("gm_game_stop", self._with_project("gm_game_stop", project_root, {}))
        return args, result

    async def _scenario_safe_delete(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        name = "scr_delete_smoke"
        await self._create_script(project_root, name)
        args = self._with_project(
            "gm_safe_delete",
            project_root,
            {"asset_type": "script", "asset_name": name, "dry_run": True},
        )
        result = await self._call_tool("gm_safe_delete", args)
        return args, result

    async def _scenario_doc_lookup(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        _ = project_root
        args = {"function_name": "draw_sprite"}
        result = await self._call_tool("gm_doc_lookup", args)
        return args, result

    async def _scenario_doc_search(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        _ = project_root
        args = {"query": "draw_"}
        result = await self._call_tool("gm_doc_search", args)
        return args, result

    async def _prepare_event_object(self, project_root: Path, *, with_step_event: bool) -> str:
        obj_name = "o_evt_smoke"
        await self._create_object(project_root, obj_name)
        if with_step_event:
            add_args = self._with_project(
                "gm_event_add",
                project_root,
                {"object": obj_name, "event": "step"},
            )
            await self._ensure_ok("gm_event_add", add_args, label="precondition")
        return obj_name

    async def _scenario_event_add(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=False)
        args = self._with_project("gm_event_add", project_root, {"object": obj_name, "event": "step"})
        result = await self._call_tool("gm_event_add", args)
        return args, result

    async def _scenario_event_duplicate(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=True)
        args = self._with_project(
            "gm_event_duplicate",
            project_root,
            {"object": obj_name, "source_event": "step:0", "target_event": "step:1"},
        )
        result = await self._call_tool("gm_event_duplicate", args)
        return args, result

    async def _scenario_event_fix(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=True)
        args = self._with_project("gm_event_fix", project_root, {"object": obj_name})
        result = await self._call_tool("gm_event_fix", args)
        return args, result

    async def _scenario_event_list(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=True)
        args = self._with_project("gm_event_list", project_root, {"object": obj_name})
        result = await self._call_tool("gm_event_list", args)
        return args, result

    async def _scenario_event_remove(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=True)
        args = self._with_project(
            "gm_event_remove",
            project_root,
            {"object": obj_name, "event": "step:0"},
        )
        result = await self._call_tool("gm_event_remove", args)
        return args, result

    async def _scenario_event_validate(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        obj_name = await self._prepare_event_object(project_root, with_step_event=True)
        # gm_create_object can leave a default Create_0.gml file without a matching
        # event entry; normalize first so validate checks a healthy object.
        fix_args = self._with_project("gm_event_fix", project_root, {"object": obj_name})
        await self._ensure_ok("gm_event_fix", fix_args, label="precondition")
        args = self._with_project("gm_event_validate", project_root, {"object": obj_name})
        result = await self._call_tool("gm_event_validate", args)
        return args, result

    async def _scenario_find_definition(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        symbol = "scr_symbol_smoke"
        await self._create_script(project_root, symbol)
        args = self._with_project("gm_find_definition", project_root, {"symbol_name": symbol})
        result = await self._call_tool("gm_find_definition", args)
        return args, result

    async def _scenario_find_references(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        symbol = "scr_symbol_smoke"
        await self._create_script(project_root, symbol)
        args = self._with_project("gm_find_references", project_root, {"symbol_name": symbol})
        result = await self._call_tool("gm_find_references", args)
        return args, result

    async def _scenario_read_asset(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        script_name = "scr_read_smoke"
        await self._create_script(project_root, script_name)
        args = self._with_project(
            "gm_read_asset",
            project_root,
            {"asset_identifier": f"scripts/{script_name}/{script_name}.yy"},
        )
        result = await self._call_tool("gm_read_asset", args)
        return args, result

    async def _prepare_room_object_layer(self, project_root: Path) -> tuple[str, str, str]:
        room = "r_room_smoke"
        obj = "o_room_smoke"
        layer = "SmokeInstances"
        await self._create_room(project_root, room)
        await self._create_object(project_root, obj)
        add_layer_args = self._with_project(
            "gm_room_layer_add",
            project_root,
            {"room_name": room, "layer_type": "instance", "layer_name": layer, "depth": 0},
        )
        await self._ensure_ok("gm_room_layer_add", add_layer_args, label="precondition")
        return room, obj, layer

    def _first_instance_id(self, project_root: Path, room_name: str) -> str:
        room_yy = project_root / "rooms" / room_name / f"{room_name}.yy"
        room_data = load_json_loose(room_yy)
        if not isinstance(room_data, dict):
            raise RuntimeError(f"Failed to read room data: {room_yy}")
        for layer in room_data.get("layers", []):
            if not isinstance(layer, dict):
                continue
            for inst in layer.get("instances", []):
                if isinstance(inst, dict) and isinstance(inst.get("name"), str):
                    return inst["name"]
        raise RuntimeError(f"No instance found in room {room_name}")

    async def _scenario_visual(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        tool = self._current_tool
        payload: Dict[str, Any] = {}
        if tool.startswith("gm_sprite_"):
            await self._create_sprite(project_root, "spr_pivot")
            payload["sprite_name"] = "spr_pivot"
            if tool == "gm_sprite_origin_set":
                payload.update(origin="middle_center")
            else:
                payload.update(mode="full")
        else:
            room, obj, layer = await self._prepare_room_object_layer(project_root)
            payload["room_name"] = room
            if tool == "gm_room_instance_modify":
                args = self._with_project(
                    "gm_room_instance_add",
                    project_root,
                    {"room_name": room, "object_name": obj, "x": 64, "y": 64, "layer": layer},
                )
                await self._ensure_ok("gm_room_instance_add", args, label="placement")
                payload.update(instance_id=self._first_instance_id(project_root, room), x=128, rotation=90)
            elif tool == "gm_room_camera_set":
                payload.update(enabled=True, visible=True, camera=[0, 0, 320, 180], follow=obj)
        if tool != "gm_room_preview":
            payload["dry_run"] = False
        args = self._with_project(tool, project_root, payload)
        return args, await self._call_tool(tool, args)

    async def _scenario_room_instance_add(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room, obj, layer = await self._prepare_room_object_layer(project_root)
        args = self._with_project(
            "gm_room_instance_add",
            project_root,
            {"room_name": room, "object_name": obj, "x": 64, "y": 64, "layer": layer},
        )
        result = await self._call_tool("gm_room_instance_add", args)
        return args, result

    async def _scenario_room_instance_list(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room, obj, layer = await self._prepare_room_object_layer(project_root)
        add_args = self._with_project(
            "gm_room_instance_add",
            project_root,
            {"room_name": room, "object_name": obj, "x": 64, "y": 64, "layer": layer},
        )
        await self._ensure_ok("gm_room_instance_add", add_args, label="precondition")
        args = self._with_project("gm_room_instance_list", project_root, {"room_name": room})
        result = await self._call_tool("gm_room_instance_list", args)
        return args, result

    async def _scenario_room_instance_remove(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room, obj, layer = await self._prepare_room_object_layer(project_root)
        add_args = self._with_project(
            "gm_room_instance_add",
            project_root,
            {"room_name": room, "object_name": obj, "x": 64, "y": 64, "layer": layer},
        )
        await self._ensure_ok("gm_room_instance_add", add_args, label="precondition")
        instance_id = self._first_instance_id(project_root, room)
        args = self._with_project(
            "gm_room_instance_remove",
            project_root,
            {"room_name": room, "instance_id": instance_id},
        )
        result = await self._call_tool("gm_room_instance_remove", args)
        return args, result

    async def _scenario_room_layer_add(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room = "r_layer_smoke"
        await self._create_room(project_root, room)
        args = self._with_project(
            "gm_room_layer_add",
            project_root,
            {"room_name": room, "layer_type": "instance", "layer_name": "LayerSmoke", "depth": 0},
        )
        result = await self._call_tool("gm_room_layer_add", args)
        return args, result

    async def _scenario_room_layer_list(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room = "r_layer_smoke"
        await self._create_room(project_root, room)
        args = self._with_project("gm_room_layer_list", project_root, {"room_name": room})
        result = await self._call_tool("gm_room_layer_list", args)
        return args, result

    async def _scenario_room_layer_remove(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room = "r_layer_smoke"
        await self._create_room(project_root, room)
        add_args = self._with_project(
            "gm_room_layer_add",
            project_root,
            {"room_name": room, "layer_type": "instance", "layer_name": "LayerSmoke", "depth": 0},
        )
        await self._ensure_ok("gm_room_layer_add", add_args, label="precondition")
        args = self._with_project(
            "gm_room_layer_remove",
            project_root,
            {"room_name": room, "layer_name": "LayerSmoke"},
        )
        result = await self._call_tool("gm_room_layer_remove", args)
        return args, result

    async def _scenario_room_ops_delete(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room = "r_ops_delete_smoke"
        await self._create_room(project_root, room)
        args = self._with_project("gm_room_ops_delete", project_root, {"room_name": room, "dry_run": True})
        result = await self._call_tool("gm_room_ops_delete", args)
        return args, result

    async def _scenario_room_ops_duplicate(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        source = "r_ops_src_smoke"
        target = "r_ops_dup_smoke"
        await self._create_room(project_root, source)
        args = self._with_project(
            "gm_room_ops_duplicate",
            project_root,
            {"source_room": source, "new_name": target},
        )
        result = await self._call_tool("gm_room_ops_duplicate", args)
        return args, result

    async def _scenario_room_ops_rename(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        room = "r_ops_rename_src"
        await self._create_room(project_root, room)
        args = self._with_project(
            "gm_room_ops_rename",
            project_root,
            {"room_name": room, "new_name": "r_ops_rename_dst"},
        )
        result = await self._call_tool("gm_room_ops_rename", args)
        return args, result

    async def _start_background_run(self, project_root: Path, *, enable_bridge: str = "false") -> Any:
        args = self._with_project(
            "gm_run",
            project_root,
            {
                "background": True,
                "runtime": "VM",
                "enable_bridge": enable_bridge,
                "output_mode": "tail",
                "tail_lines": 40,
                "quiet": True,
            },
        )
        return await self._ensure_ok("gm_run", args, label="precondition")

    async def _scenario_run(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project(
            "gm_run",
            project_root,
            {
                "background": True,
                "runtime": "VM",
                "enable_bridge": "false",
                "output_mode": "tail",
                "tail_lines": 40,
                "quiet": True,
            },
        )
        result = await self._call_tool("gm_run", args)
        return args, result

    async def _scenario_run_status(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._start_background_run(project_root, enable_bridge="false")
        args = self._with_project("gm_run_status", project_root, {"quiet": True})
        result = await self._call_tool("gm_run_status", args)
        return args, result

    async def _scenario_run_stop(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        await self._start_background_run(project_root, enable_bridge="false")
        args = self._with_project("gm_run_stop", project_root, {"quiet": True})
        result = await self._call_tool("gm_run_stop", args)
        return args, result

    async def _scenario_run_logs(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        client = FakeBridgeClient(project_root)
        client.start()
        try:
            args = self._with_project("gm_run_logs", project_root, {"lines": 5})
            result = await self._call_tool("gm_run_logs", args)
            return args, result
        finally:
            client.stop()

    async def _scenario_run_command(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        client = FakeBridgeClient(project_root)
        client.start()
        try:
            args = self._with_project(
                "gm_run_command",
                project_root,
                {"command": "ping", "timeout": 2.0},
            )
            result = await self._call_tool("gm_run_command", args)
            return args, result
        finally:
            client.stop()

    async def _scenario_runtime_pin(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        list_args = self._with_project("gm_runtime_list", project_root, {})
        listing = await self._call_tool("gm_runtime_list", list_args)
        version = None
        if isinstance(listing, dict):
            version = listing.get("active_version")
            if not version:
                runtimes = listing.get("runtimes") or []
                if runtimes and isinstance(runtimes[0], dict):
                    version = runtimes[0].get("version")
        if not isinstance(version, str) or not version:
            raise RuntimeError("Could not determine runtime version for gm_runtime_pin")
        args = self._with_project("gm_runtime_pin", project_root, {"version": version})
        result = await self._call_tool("gm_runtime_pin", args)
        return args, result

    async def _scenario_runtime_unpin(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        pin_args, _ = await self._scenario_runtime_pin(project_root)
        _ = pin_args
        args = self._with_project("gm_runtime_unpin", project_root, {})
        result = await self._call_tool("gm_runtime_unpin", args)
        return args, result

    async def _scenario_search_references(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project(
            "gm_search_references",
            project_root,
            {"pattern": "textureGroupId", "scope": "all", "max_results": 20},
        )
        result = await self._call_tool("gm_search_references", args)
        return args, result

    async def _scenario_sprite_add_frame(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        sprite = "spr_frames_add_smoke"
        await self._create_sprite(project_root, sprite, frame_count=1)
        args = self._with_project(
            "gm_sprite_add_frame",
            project_root,
            {"sprite_path": f"sprites/{sprite}/{sprite}.yy"},
        )
        result = await self._call_tool("gm_sprite_add_frame", args)
        return args, result

    async def _scenario_sprite_duplicate_frame(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        sprite = "spr_frames_dup_smoke"
        await self._create_sprite(project_root, sprite, frame_count=2)
        args = self._with_project(
            "gm_sprite_duplicate_frame",
            project_root,
            {"sprite_path": f"sprites/{sprite}/{sprite}.yy", "source_position": 0, "target_position": 1},
        )
        result = await self._call_tool("gm_sprite_duplicate_frame", args)
        return args, result

    async def _scenario_sprite_frame_count(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        sprite = "spr_frames_count_smoke"
        await self._create_sprite(project_root, sprite, frame_count=3)
        args = self._with_project(
            "gm_sprite_frame_count",
            project_root,
            {"sprite_path": f"sprites/{sprite}/{sprite}.yy"},
        )
        result = await self._call_tool("gm_sprite_frame_count", args)
        return args, result

    async def _scenario_sprite_import_strip(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        source = project_root / "smoke_strip.png"
        if not source.exists():
            source = project_root / "smoke_a.png"
        if not source.exists():
            source = project_root / "smoke_import.png"
            _write_minimal_png(source)
        args = self._with_project(
            "gm_sprite_import_strip",
            project_root,
            # The server accepts only project-relative PNG inputs.
            {"name": "spr_strip_smoke", "source": source.relative_to(project_root).as_posix(), "layout": "horizontal"},
        )
        result = await self._call_tool("gm_sprite_import_strip", args)
        return args, result

    async def _scenario_sprite_remove_frame(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        sprite = "spr_frames_remove_smoke"
        await self._create_sprite(project_root, sprite, frame_count=2)
        args = self._with_project(
            "gm_sprite_remove_frame",
            project_root,
            {"sprite_path": f"sprites/{sprite}/{sprite}.yy", "position": 1},
        )
        result = await self._call_tool("gm_sprite_remove_frame", args)
        return args, result

    async def _scenario_texture_group_create(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project(
            "gm_texture_group_create",
            project_root,
            {"name": "tg_create_smoke", "template": "Default", "dry_run": False},
        )
        result = await self._call_tool("gm_texture_group_create", args)
        return args, result

    async def _scenario_texture_group_read(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project("gm_texture_group_read", project_root, {"name": "Default"})
        result = await self._call_tool("gm_texture_group_read", args)
        return args, result

    async def _scenario_texture_group_members(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        args = self._with_project("gm_texture_group_members", project_root, {"group_name": "Default"})
        result = await self._call_tool("gm_texture_group_members", args)
        return args, result

    async def _scenario_texture_group_update(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        group = "tg_update_smoke"
        await self._create_texture_group(project_root, group)
        args = self._with_project(
            "gm_texture_group_update",
            project_root,
            {
                "name": group,
                "patch": {"autocrop": False, "border": 4},
                "update_existing_configs": True,
                "dry_run": False,
            },
        )
        result = await self._call_tool("gm_texture_group_update", args)
        return args, result

    async def _scenario_texture_group_rename(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        old_name = "tg_rename_smoke"
        new_name = "tg_rename_smoke_dst"
        await self._create_texture_group(project_root, old_name)
        args = self._with_project(
            "gm_texture_group_rename",
            project_root,
            {"old_name": old_name, "new_name": new_name, "update_references": True, "dry_run": False},
        )
        result = await self._call_tool("gm_texture_group_rename", args)
        return args, result

    async def _scenario_texture_group_assign(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        group = "tg_assign_smoke"
        sprite = "spr_tg_assign_smoke"
        await self._create_texture_group(project_root, group)
        await self._create_sprite(project_root, sprite, frame_count=1)
        args = self._with_project(
            "gm_texture_group_assign",
            project_root,
            {
                "group_name": group,
                "asset_identifiers": [sprite],
                "include_top_level": True,
                "update_existing_configs": True,
                "dry_run": False,
            },
        )
        result = await self._call_tool("gm_texture_group_assign", args)
        return args, result

    async def _scenario_texture_group_delete(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        group = "tg_delete_smoke"
        sprite = "spr_tg_delete_smoke"
        await self._create_texture_group(project_root, group)
        await self._create_sprite(project_root, sprite, frame_count=1)
        assign_args = self._with_project(
            "gm_texture_group_assign",
            project_root,
            {
                "group_name": group,
                "asset_identifiers": [sprite],
                "include_top_level": True,
                "update_existing_configs": True,
                "dry_run": False,
            },
        )
        await self._ensure_ok("gm_texture_group_assign", assign_args, label="precondition")
        args = self._with_project(
            "gm_texture_group_delete",
            project_root,
            {"name": group, "reassign_to": "Default", "dry_run": False},
        )
        result = await self._call_tool("gm_texture_group_delete", args)
        return args, result

    async def _scenario_workflow_duplicate(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        script = "scr_workflow_dup_src"
        await self._create_script(project_root, script)
        args = self._with_project(
            "gm_workflow_duplicate",
            project_root,
            {"asset_path": f"scripts/{script}/{script}.yy", "new_name": "scr_workflow_dup_dst"},
        )
        result = await self._call_tool("gm_workflow_duplicate", args)
        return args, result

    async def _scenario_workflow_rename(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        script = "scr_workflow_rename_src"
        await self._create_script(project_root, script)
        args = self._with_project(
            "gm_workflow_rename",
            project_root,
            {"asset_path": f"scripts/{script}/{script}.yy", "new_name": "scr_workflow_rename_dst"},
        )
        result = await self._call_tool("gm_workflow_rename", args)
        return args, result

    async def _scenario_workflow_swap_sprite(self, project_root: Path) -> tuple[Dict[str, Any], Any]:
        sprite = "spr_workflow_swap_smoke"
        await self._create_sprite(project_root, sprite, frame_count=1)
        png = project_root / "smoke_swap.png"
        _write_minimal_png(png)
        args = self._with_project(
            "gm_workflow_swap_sprite",
            project_root,
            {
                "asset_path": f"sprites/{sprite}/{sprite}.yy",
                "png": png.relative_to(project_root).as_posix(),
                "frame": 0,
            },
        )
        result = await self._call_tool("gm_workflow_swap_sprite", args)
        return args, result

    def _write_report(self, selected_tools: List[str]) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        failed = [r for r in self.records if not r.ok]
        called = [r.tool for r in self.records]
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "base_project": str(self.base_project),
            "work_root": str(self.work_root),
            "total_registered_tools": len(self.tools),
            "registered_tools": self.tools,
            "selected_tools": selected_tools,
            "unique_tools_called": len(called),
            "called_tools": called,
            "missing_tools": [t for t in selected_tools if t not in set(called)],
            "tools_all_attempts_failed": [r.tool for r in failed],
            "pass_count": len(self.records) - len(failed),
            "fail_count": len(failed),
            "results": [asdict(r) for r in self.records],
        }
        self.output_path.write_text(json.dumps(_safe_report_value(report), indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run deterministic smoke checks for every MCP tool")
    parser.add_argument(
        "--base-project",
        type=Path,
        default=DEFAULT_BASE_PROJECT,
        help="Base project fixture (the default build/mcp-smoke/base-project is generated automatically)",
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=REPO_ROOT / "build" / "mcp-smoke" / "work",
        help="Workspace root used for isolated per-tool project copies",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "build" / "reports" / "mcp_tool_smoke_report.json",
        help="Output JSON report path",
    )
    parser.add_argument(
        "--tools",
        nargs="*",
        default=None,
        help="Optional explicit tool names to run (default: all)",
    )
    parser.add_argument(
        "--exclude-tools",
        nargs="*",
        default=None,
        help="Tool names to skip",
    )
    parser.add_argument(
        "--init-minimal-base",
        action="store_true",
        help="Replace --base-project with a generated minimal project before running smoke checks",
    )
    parser.add_argument(
        "--keep-workdirs",
        action="store_true",
        help="Keep per-tool workspace directories after run",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop on first failure",
    )
    return parser.parse_args()


async def _async_main() -> int:
    args = parse_args()
    init_minimal_base = should_initialize_minimal_base(args.base_project, args.init_minimal_base)
    runner = MCPToolSmokeRunner(
        base_project=args.base_project,
        work_root=args.work_root,
        output_path=args.output,
        include_tools=args.tools,
        exclude_tools=args.exclude_tools,
        keep_workdirs=args.keep_workdirs,
        fail_fast=args.fail_fast,
        init_minimal_base=init_minimal_base,
    )
    return await runner.run()


def main() -> int:
    try:
        return asyncio.run(_async_main())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
