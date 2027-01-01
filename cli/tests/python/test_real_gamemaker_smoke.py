import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent

import scripts.run_real_gamemaker_smoke as real_smoke


class _FakeServer:
    async def call_tool(self, tool_name, arguments):
        payload = await self._call_tool_value(tool_name, arguments)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            structured_content={"result": payload},
            is_error=payload.get("ok") is False,
        )

    async def _call_tool_value(self, tool_name, arguments):
        if tool_name == "gm_create_sprite":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "smart"
            assert Path(os.environ["GM_PROJECT_ROOT"]).resolve() == Path(arguments["project_root"]).resolve()
            return {
                "ok": True,
                "transaction": {
                    "verification_policy": {"mode": "smart", "action": "compile"},
                    "compile_verification": {"ok": True},
                },
            }
        if tool_name == "gm_sprite_add_frame":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "smart"
            return {
                "ok": True,
                "transaction": {
                    "verification_policy": {"mode": "smart", "action": "defer"},
                    "pending_compile_verification": {"required": True, "operation_count": 1},
                },
            }
        if tool_name in {"gm_create_object", "gm_create_room"}:
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "off"
            project_root = Path(arguments["project_root"])
            name = arguments["name"]
            directory = "objects" if tool_name == "gm_create_object" else "rooms"
            asset_dir = project_root / directory / name
            asset_dir.mkdir(parents=True, exist_ok=True)
            payload = (
                {
                    "$GMObject": "",
                    "%Name": name,
                    "name": name,
                    "eventList": [],
                    "resourceType": "GMObject",
                }
                if tool_name == "gm_create_object"
                else {"$GMRoom": "", "%Name": name, "name": name, "resourceType": "GMRoom"}
            )
            (asset_dir / f"{name}.yy").write_text(json.dumps(payload), encoding="utf-8")
            yyp_path = next(project_root.glob("*.yyp"))
            project = json.loads(yyp_path.read_text(encoding="utf-8"))
            path = f"{directory}/{name}/{name}.yy"
            project.setdefault("resources", []).append({"id": {"name": name, "path": path}})
            if directory == "rooms":
                project.setdefault("RoomOrderNodes", []).append({"roomId": {"name": name, "path": path}})
            yyp_path.write_text(json.dumps(project), encoding="utf-8")
            return {"ok": True, "transaction": {"verification_policy": {"action": "skip"}}}
        if tool_name == "gm_event_add":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "smart"
            project_root = Path(arguments["project_root"])
            object_dir = project_root / "objects" / arguments["object"]
            object_dir.mkdir(parents=True, exist_ok=True)
            object_path = object_dir / f"{arguments['object']}.yy"
            object_data = json.loads(object_path.read_text(encoding="utf-8"))
            object_data["eventList"] = [
                {
                    "$GMEvent": "v1",
                    "%Name": "Collision_o_real_smoke_collision_target",
                    "name": "Collision_o_real_smoke_collision_target",
                    "eventType": 4,
                    "eventNum": 0,
                    "collisionObjectId": {
                        "name": "o_real_smoke_collision_target",
                        "path": "objects/o_real_smoke_collision_target/o_real_smoke_collision_target.yy",
                    },
                }
            ]
            object_path.write_text(json.dumps(object_data), encoding="utf-8")
            (object_dir / "Collision_o_real_smoke_collision_target.gml").write_text("// collision\n")
            return {
                "ok": True,
                "transaction": {"verification_policy": {"mode": "smart", "action": "defer"}},
            }
        if tool_name == "gm_workflow_duplicate":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "off"
            project_root = Path(arguments["project_root"])
            source_name = "r_real_smoke_order_source"
            new_name = arguments["new_name"]
            source_dir = project_root / "rooms" / source_name
            destination = project_root / "rooms" / new_name
            shutil.copytree(source_dir, destination)
            (destination / f"{source_name}.yy").rename(destination / f"{new_name}.yy")
            room = json.loads((destination / f"{new_name}.yy").read_text(encoding="utf-8"))
            room["name"] = room["%Name"] = new_name
            (destination / f"{new_name}.yy").write_text(json.dumps(room), encoding="utf-8")
            yyp_path = next(project_root.glob("*.yyp"))
            project = json.loads(yyp_path.read_text(encoding="utf-8"))
            new_path = f"rooms/{new_name}/{new_name}.yy"
            project["resources"].append({"id": {"name": new_name, "path": new_path}})
            project["RoomOrderNodes"].append({"roomId": {"name": new_name, "path": new_path}})
            yyp_path.write_text(json.dumps(project), encoding="utf-8")
            return {"ok": True, "transaction": {"verification_policy": {"action": "skip"}}}
        if tool_name == "gm_safe_delete":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "off"
            project_root = Path(arguments["project_root"])
            name = arguments["asset_name"]
            shutil.rmtree(project_root / "rooms" / name)
            yyp_path = next(project_root.glob("*.yyp"))
            project = json.loads(yyp_path.read_text(encoding="utf-8"))
            project["resources"] = [entry for entry in project["resources"] if entry["id"]["name"] != name]
            project["RoomOrderNodes"] = [
                entry for entry in project["RoomOrderNodes"] if entry["roomId"]["name"] != name
            ]
            yyp_path.write_text(json.dumps(project), encoding="utf-8")
            return {"ok": True, "transaction": {"verification_policy": {"action": "skip"}}}
        if tool_name == "gm_workflow_rename":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "smart"
            project_root = Path(arguments["project_root"])
            old_name = "o_real_smoke_collision_target"
            new_name = arguments["new_name"]
            old_dir = project_root / "objects" / old_name
            new_dir = project_root / "objects" / new_name
            old_dir.rename(new_dir)
            (new_dir / f"{old_name}.yy").rename(new_dir / f"{new_name}.yy")
            target = json.loads((new_dir / f"{new_name}.yy").read_text(encoding="utf-8"))
            target["name"] = target["%Name"] = new_name
            (new_dir / f"{new_name}.yy").write_text(json.dumps(target), encoding="utf-8")
            source_path = project_root / "objects/o_real_smoke_collision_source/o_real_smoke_collision_source.yy"
            source = json.loads(source_path.read_text(encoding="utf-8"))
            event = source["eventList"][0]
            event["%Name"] = event["name"] = f"Collision_{new_name}"
            event["collisionObjectId"] = {
                "name": new_name,
                "path": f"objects/{new_name}/{new_name}.yy",
            }
            source_path.write_text(json.dumps(source), encoding="utf-8")
            old_collision = source_path.parent / f"Collision_{old_name}.gml"
            old_collision.rename(source_path.parent / f"Collision_{new_name}.gml")
            return {
                "ok": True,
                "transaction": {
                    "verification_policy": {"mode": "smart", "action": "compile"},
                    "compile_verification": {"ok": True},
                },
            }
        if tool_name == "gm_verification_flush":
            assert os.environ["GMS_MCP_POST_MUTATION_VERIFY"] == "smart"
            return {
                "ok": True,
                "compiled": True,
                "compile_verification": {"ok": True},
                "pending_compile_verification": None,
            }
        if tool_name in {
            "gm_texture_group_create",
            "gm_texture_group_assign",
            "gm_texture_group_delete",
        }:
            return {"ok": True, "transaction": {"verification_policy": {"action": "skip"}}}
        return {"ok": False, "error": f"unexpected tool {tool_name}"}


class _FakeClient:
    def __init__(self, server, *, elicitation_callback=None, **_kwargs):
        self.server = server
        self.elicitation_callback = elicitation_callback

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def call_tool(self, tool_name, arguments):
        arguments = dict(arguments)
        if tool_name == "gm_create_object":
            project_root = Path(arguments["project_root"])
            if project_root.joinpath("objects", arguments["name"]).exists():
                answer = await self.elicitation_callback(None, None)
                decision = answer.content or {}
                if decision.get("action") == "cancel":
                    payload = {"ok": False, "cancelled": True}
                    return CallToolResult(
                        content=[TextContent(type="text", text=json.dumps(payload))],
                        structured_content={"result": payload},
                        is_error=True,
                    )
                arguments["name"] = decision["replacement_name"]
        if tool_name == "gm_safe_delete" and arguments.get("asset_type") == "object":
            answer = await self.elicitation_callback(None, None)
            decision = answer.content or {}
            if decision.get("action") == "cancel":
                payload = {"ok": False, "cancelled": True}
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(payload))],
                    structured_content={"result": payload},
                    is_error=True,
                )
        return await self.server.call_tool(tool_name, arguments)


class TestRealGameMakerSmoke(unittest.TestCase):
    def test_compile_diagnostics_allowlist_categories_without_publishing_output(self):
        result = {
            "error": {
                "details": {
                    "compile_verification": {
                        "exit_code": 127,
                        "compile_stage_ok": False,
                        "timed_out": False,
                        "attempt_count": 1,
                        "stdout_tail": "/private/project/compiler: error while loading shared libraries: libExample.so.1",
                        "stderr_tail": "System.DllNotFoundException for private@example.com",
                    }
                }
            }
        }

        diagnostics = real_smoke._safe_compile_diagnostics(result)
        report = real_smoke._certification_report(
            {"ok": False, "status": "failed", "diagnostics": diagnostics},
            fixture={"name": "gm-2024", "host_platform": "linux"},
            runtime={"ok": True, "version": "2024.14.4.268"},
        )
        serialized = json.dumps(report)

        self.assertEqual(report["diagnostics"]["category"], "missing_shared_library")
        self.assertEqual(report["diagnostics"]["missing_library"], "libExample.so.1")
        self.assertEqual(report["diagnostics"]["exception_type"], "System.DllNotFoundException")
        self.assertNotIn("/private/project", serialized)
        self.assertNotIn("private@example.com", serialized)
        self.assertNotIn("stdout_tail", serialized)
        self.assertNotIn("stderr_tail", serialized)

    def test_synthetic_fixtures_are_deterministic_and_studio_free(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first = real_smoke.create_synthetic_project(
                root / "first",
                project_name="gms_mcp_smoke_2026_lts",
                ide_version="2026.1.1.34",
            )
            second = real_smoke.create_synthetic_project(
                root / "second",
                project_name="gms_mcp_smoke_2026_lts",
                ide_version="2026.1.1.34",
            )
            first_bytes = first.read_bytes()
            second_bytes = second.read_bytes()
            room_bytes = (first.parent / "rooms/r_mcp_smoke/r_mcp_smoke.yy").read_bytes()
            project = json.loads(first_bytes)
            room = json.loads(room_bytes)

        self.assertEqual(first_bytes, second_bytes)
        self.assertNotIn(b"\r", first_bytes)
        self.assertNotIn(b"\r", room_bytes)
        self.assertEqual(project["name"], "gms_mcp_smoke_2026_lts")
        self.assertEqual(project["IncludedFiles"], [])
        self.assertEqual(project["ForcedPrefabProjectReferences"], [])
        self.assertEqual(
            project["resources"], [{"id": {"name": "r_mcp_smoke", "path": "rooms/r_mcp_smoke/r_mcp_smoke.yy"}}]
        )
        self.assertEqual(room["parent"]["path"], "folders/Rooms.yy")

    def test_main_runs_smart_verification_sequence_against_project_copy(self):
        runtime = SimpleNamespace(
            is_valid=True,
            version="runtime-test",
            channel="stable",
            path="/tmp/runtime",
            igor_path="/tmp/runtime/bin/Igor",
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            work_root = temp_path / "work"
            output = temp_path / "smoke.json"
            reference_yyp = real_smoke.create_synthetic_project(
                temp_path / "reference",
                project_name="gms_mcp_smoke_2026_lts",
                ide_version="2026.1.1.34",
            )
            expected_hash = hashlib.sha256(reference_yyp.read_bytes()).hexdigest()
            argv = [
                "run_real_gamemaker_smoke.py",
                "--work-root",
                str(work_root),
                "--output",
                str(output),
                "--fixture-name",
                "gm-2026-lts",
                "--expected-runtime-version",
                "runtime-*",
            ]

            with (
                patch.dict(os.environ, {"GM_PROJECT_ROOT": "previous-project"}, clear=False),
                patch.object(sys, "argv", argv),
                patch.object(real_smoke.platform, "system", return_value="Linux"),
                patch.object(real_smoke.RuntimeManager, "select", return_value=runtime),
                patch.object(real_smoke, "build_server", return_value=_FakeServer()),
                patch.object(real_smoke, "Client", _FakeClient),
                patch.object(real_smoke, "_visual_smoke", return_value={"ok": True}) as visual,
                patch.object(real_smoke, "_refactor_smoke", return_value={"ok": True}) as refactor,
            ):
                exit_code = real_smoke.main()
                self.assertEqual(os.environ["GM_PROJECT_ROOT"], "previous-project")

            report = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["fixture"]["name"], "gm-2026-lts")
        self.assertEqual(report["fixture"]["host_platform"], "linux")
        self.assertEqual(report["fixture"]["expected_runtime_version"], "runtime-*")
        self.assertEqual(report["fixture"]["source_yyp_name"], "gms_mcp_smoke_2026_lts.yyp")
        self.assertEqual(report["fixture"]["source_yyp_sha256"], expected_hash)
        self.assertEqual(report["fixture"]["source_ide_version"], "2026.1.1.34")
        serialized_report = json.dumps(report)
        self.assertNotIn(str(work_root), serialized_report)
        self.assertNotIn("/tmp/runtime", serialized_report)
        self.assertNotIn("source_project", report)
        self.assertNotIn("work_project", report)
        self.assertNotIn("results", report)
        visual.assert_awaited_once()
        self.assertTrue(report["checks"]["visual_edit_compiled_and_undone"])
        refactor.assert_awaited_once()
        self.assertTrue(report["checks"]["gml_refactor_compiled_and_undone"])
        self.assertTrue(report["checks"]["high_risk_mutation_compiled"])
        self.assertTrue(report["checks"]["batchable_mutation_deferred"])
        self.assertTrue(report["checks"]["deferred_batch_flushed"])
        self.assertTrue(report["checks"]["collision_reference_emitted"])
        self.assertTrue(report["checks"]["collision_event_compiled"])

    def test_main_rejects_timeout_shorter_than_platform_cleanup_bound(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            output = temp_path / "smoke.json"
            argv = [
                "run_real_gamemaker_smoke.py",
                "--output",
                str(output),
                "--fixture-name",
                "gm-2024",
                "--expected-runtime-version",
                "2024.14.4.268",
                "--timeout-seconds",
                "30",
                "--required",
            ]
            runtime_report = {
                "ok": True,
                "version": "2024.14.4.268",
                "channel": "stable",
                "path": "/tmp/runtime",
                "igor_path": "/tmp/runtime/Igor",
            }

            with (
                patch.object(sys, "argv", argv),
                patch.object(real_smoke, "_runtime_report", return_value=runtime_report),
                patch.object(real_smoke, "build_server") as server_mock,
            ):
                exit_code = real_smoke.main()

            report = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 1)
        self.assertIn("at least 120 seconds", report["message"])
        server_mock.assert_not_called()

    def test_expected_runtime_version_mismatch_fails_required_fixture(self):
        runtime = SimpleNamespace(
            is_valid=True,
            version="2024.13.1",
            channel="stable",
            path="/tmp/runtime",
            igor_path="/tmp/runtime/bin/Igor",
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            output = temp_path / "smoke.json"
            argv = [
                "run_real_gamemaker_smoke.py",
                "--output",
                str(output),
                "--fixture-name",
                "gm-2026-lts",
                "--expected-runtime-version",
                "2026.*",
                "--required",
            ]

            with (
                patch.object(sys, "argv", argv),
                patch.object(real_smoke.RuntimeManager, "list_installed", return_value=[]),
                patch.object(real_smoke.RuntimeManager, "select", return_value=runtime),
            ):
                exit_code = real_smoke.main()

            report = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["fixture"]["name"], "gm-2026-lts")
        self.assertEqual(report["runtime"]["version"], "2024.13.1")
        self.assertIn("does not match", report["message"])

    def test_runtime_version_match_is_exact_without_glob(self):
        self.assertTrue(real_smoke._runtime_version_matches("2024.14.4.268", "2024.14.4.268"))
        self.assertFalse(real_smoke._runtime_version_matches("2024.14.4.268999", "2024.14.4.268"))
        self.assertTrue(real_smoke._runtime_version_matches("2024.14.4.268", "2024.*"))


if __name__ == "__main__":
    unittest.main()
