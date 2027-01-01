"""Compile allowed edits on an isolated copy and publish exact file versions."""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gms_helpers.agent_locks import DirectoryLock
from gms_helpers.path_safety import look_again, private_directory, project_relative_path
from gms_helpers.run_status import ensure_state_directory
from gms_helpers.transactions import (
    GameMakerProjectTransaction,
    _changed_project_paths,
    _snapshot_state,
    _valid_relative_path,
    mark_transaction_path_owned,
    transactional_rmdir,
    transactional_unlink,
)
from gms_helpers.utils import atomic_write_bytes, atomic_write_text
from .dry_run_policy import destructive_policy_preflight

# Explicit allowlist. A newly registered tool must be reviewed before it can run on a copy.
EDIT_TOOLS = {
    "gm_room_camera_set": "rooms",
    "gm_room_instance_modify": "rooms",
    "gm_sprite_origin_set": "assets",
    "gm_sprite_mask_set": "assets",
    "gm_gml_edit_function": "gml",
    "gm_gml_rename_symbol": "gml",
    "gm_asset_move": "assets",
    "gm_audio_group_create": "assets",
    "gm_config_add": "assets",
    "gm_create_animcurve": "assets",
    "gm_create_folder": "assets",
    "gm_create_font": "assets",
    "gm_create_note": "assets",
    "gm_create_object": "assets",
    "gm_create_path": "assets",
    "gm_create_room": "assets",
    "gm_create_script": "assets",
    "gm_create_sequence": "assets",
    "gm_create_shader": "assets",
    "gm_create_sound": "assets",
    "gm_create_sprite": "assets",
    "gm_create_tileset": "assets",
    "gm_create_timeline": "assets",
    "gm_event_add": "events",
    "gm_event_duplicate": "events",
    "gm_event_fix": "events",
    "gm_event_remove": "events",
    "gm_included_file_add": "assets",
    "gm_included_file_remove": "assets",
    "gm_room_instance_add": "rooms",
    "gm_room_instance_remove": "rooms",
    "gm_room_layer_add": "rooms",
    "gm_room_layer_remove": "rooms",
    "gm_room_ops_delete": "rooms",
    "gm_room_ops_duplicate": "rooms",
    "gm_room_ops_rename": "rooms",
    "gm_room_tilemap_patch": "map",
    "gm_safe_delete": "core",
    "gm_sprite_add_frame": "core",
    "gm_sprite_duplicate_frame": "core",
    "gm_sprite_import_strip": "core",
    "gm_sprite_remove_frame": "core",
    "gm_texture_group_assign": "texture-groups",
    "gm_texture_group_create": "texture-groups",
    "gm_texture_group_delete": "texture-groups",
    "gm_texture_group_rename": "texture-groups",
    "gm_texture_group_update": "texture-groups",
    "gm_workflow_duplicate": "core",
    "gm_workflow_rename": "core",
    "gm_workflow_swap_sprite": "core",
    "gm_yyp_normalize_order": "assets",
    "gm_yyp_register": "assets",
    "gm_yyp_unregister": "assets",
}
DRY_RUN_TOOLS = (
    "gm_room_camera_set",
    "gm_room_instance_modify",
    "gm_sprite_origin_set",
    "gm_sprite_mask_set",
    "gm_gml_edit_function",
    "gm_gml_rename_symbol",
    "gm_room_ops_delete",
    "gm_room_tilemap_patch",
    "gm_safe_delete",
    "gm_texture_group_assign",
    "gm_texture_group_create",
    "gm_texture_group_delete",
    "gm_texture_group_rename",
    "gm_texture_group_update",
)

MAX_BYTES = 64 * 1024 * 1024
MAX_RECORDS = 20
ID = re.compile("[a-f0-9]{64}")
Record = dict[str, Any]


def _store(root: Path) -> Path:
    key = hashlib.sha256(os.fsencode(os.path.normcase(root))).hexdigest()
    directory = Path.home() / ".gms-mcp" / "changes" / key
    if directory.resolve().is_relative_to(root):
        raise ValueError("History must be stored outside the project.")
    return private_directory(directory)


def _index(root: Path) -> list[Record]:
    path = root / ".gms_mcp" / "edit_history.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Invalid history index.")
    if not path.exists():
        return []
    if path.stat().st_size > 16384:
        raise ValueError("Invalid history index.")
    rows = json.loads(path.read_bytes())
    if (
        not isinstance(rows, list)
        or len(rows) > MAX_RECORDS
        or any(
            not isinstance(row, dict)
            or not ID.fullmatch(str(row.get("change_id")))
            or row.get("state") not in ("applied", "undone")
            for row in rows
        )
    ):
        raise ValueError("Invalid history index.")
    return rows


def _save_index(root: Path, rows: list[Record]) -> None:
    state = root / ".gms_mcp"
    ensure_state_directory(state)
    atomic_write_text(state / "edit_history.json", json.dumps(rows))


def _record_path(store: Path, key: str) -> Path:
    if not ID.fullmatch(key):
        raise ValueError("Invalid change ID.")
    return store / (key + ".json")


def _load(store: Path, key: str) -> Record:
    path = _record_path(store, key)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Change unavailable or expired. Preview the edit again.")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != key:
        raise ValueError("History record failed its integrity check.")
    return json.loads(data)


def _save(root: Path, record: Record) -> str:
    # Keep separate allowances for pending previews and committed changes. Never
    # evict an undo record to make space for speculative work.
    store = _store(root)
    with DirectoryLock("retention.lock", directory=store):
        return _save_locked(root, store, record)


def _save_locked(root: Path, store: Path, record: Record) -> str:
    keep = {row["change_id"] for row in _index(root)}
    data = json.dumps(record, separators=(",", ":")).encode()
    if len(data) > MAX_BYTES:
        raise ValueError("Change exceeds the private history size limit.")
    pending = [p for p in store.glob("*.json") if ID.fullmatch(p.stem) and p.stem not in keep and not p.is_symlink()]
    size = len(data)
    for index, path in enumerate(sorted(pending, key=lambda p: p.stat().st_mtime_ns, reverse=True), 1):
        size += path.stat().st_size
        if index >= MAX_RECORDS or size > MAX_BYTES:
            path.unlink()
    key = hashlib.sha256(data).hexdigest()
    atomic_write_bytes(_record_path(store, key), data)
    return key


def _append(root: Path, key: str, rows: list[Record]) -> None:
    store = _store(root)
    retained = []
    size = 0
    for row in [{"change_id": key, "state": "applied"}, *rows]:
        path = _record_path(store, row["change_id"])
        if not path.is_file() or path.is_symlink():
            if row["change_id"] == key:
                raise ValueError("Preview expired. Preview the edit again.")
            continue
        size += path.stat().st_size
        if size > MAX_BYTES or len(retained) >= MAX_RECORDS:
            break
        retained.append(row)
    _save_index(root, retained)


def history(root: Path) -> Record:
    entries = []
    for row in _index(root):
        try:
            record = _load(_store(root), row["change_id"])
        except ValueError:
            entries.append({**row, "available": False})
            continue
        entries.append(
            {
                **row,
                "available": True,
                "created": record["created"],
                "tools": record["tools"],
                "paths": list(record["paths"]),
            }
        )
    return {"ok": True, "changes": entries}


def _target(root: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or not _valid_relative_path(name)
        or any(part.startswith(".") for part in Path(name).parts)
    ):
        raise ValueError("Unsupported change path.")
    path = project_relative_path(name, project_root=root)
    if path != root / name or path.is_symlink():
        raise ValueError("Cannot edit a linked path.")
    return path


def _version(path: Path) -> Record | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode) & 0o777
    if stat.S_ISDIR(info.st_mode):
        return {"mode": mode}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError("Unsupported or oversized file in change.")
    return {"mode": mode, "data": base64.b64encode(path.read_bytes()).decode("ascii")}


def _input_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _record(root: Path, steps: list[Record], paths: dict[str, Any], inputs: set[Path] | None = None) -> Record:
    if not paths:
        raise ValueError("No project changes.")
    guard = {}
    inputs = set(inputs or ())
    names = set()
    for step in steps:
        args = step["arguments"]
        if step["tool"] == "gm_sprite_mask_set" and args["mode"] == "automatic":
            from gms_helpers.visual_edit import resource, frame_path

            path, sprite = resource(root, args["sprite_name"], "GMSprite")
            inputs.update(frame_path(path, f) for f in sprite["frames"])
        if step["tool"] == "gm_gml_rename_symbol":
            names.update([args["symbol_name"].split(".")[-1], args["new_name"]])
        elif step["tool"] == "gm_gml_edit_function":
            names.add(args["function_name"])
    if names:
        from gms_helpers.gml_index.intelligence import reference_guard

        guard = {"names": sorted(names), "versions": reference_guard(root, sorted(names), set(paths))}
    return {
        "tools": [step["tool"] for step in steps],
        "gml_guard": guard,
        "visual_inputs": {
            p.relative_to(root).as_posix(): _input_hash(p)
            for p in inputs
            if p.relative_to(root).as_posix() not in paths
        },
        "paths": paths,
        "nonce": secrets.token_hex(16),
        "created": datetime.now(timezone.utc).isoformat(),
    }


def remember_edit(tx: GameMakerProjectTransaction, tool: str, arguments: Record) -> None:
    """Record direct tool calls too, inside the transaction that performed the edit."""
    if tool not in EDIT_TOOLS:
        return
    paths = {}
    size = 0
    for name, backup, target in tx.edit_versions():
        _target(tx.project_root, name)
        old = _version(backup) if backup is not None else None
        new = _version(target)
        if old != new:
            size += sum(len((v or {}).get("data", "")) for v in (old, new))
            if size > MAX_BYTES:
                raise ValueError("Change exceeds the private history size limit.")
            paths[name] = [old, new]
    if paths:
        root = tx.project_root
        _append(root, _save(root, _record(root, [{"tool": tool, "arguments": arguments}], paths)), _index(root))


def _describe(record: Record) -> list[Record]:
    descriptions = []
    remaining = 32000
    for name, (old, new) in record["paths"].items():
        kind = "created" if old is None else "deleted" if new is None else "modified"
        item: Record = {"path": name, "action": kind}
        descriptions.append(item)
        if "data" not in (new or old or {}):
            item["directory"] = True
            continue
        versions = [base64.b64decode((entry or {}).get("data", "")) for entry in (old, new)]
        item["sha256"] = [hashlib.sha256(v).hexdigest() if e else None for v, e in zip(versions, (old, new))]
        try:
            a, b = [v.decode("utf-8") for v in versions]
        except UnicodeError:
            item["binary"] = True
            continue
        if "\0" in a or "\0" in b:
            item["binary"] = True
        elif not remaining or len(a) + len(b) > 512000:
            item["truncated"] = True
        else:
            diff = "\n".join(
                difflib.unified_diff(a.splitlines(), b.splitlines(), "a/" + name, "b/" + name, lineterm="")
            )
            item["diff"] = diff[:remaining]
            if len(diff) > remaining:
                item["truncated"] = True
            remaining -= len(item["diff"])
    return descriptions


async def worker() -> None:
    """No client-selected executable, root, imports or configuration in this process."""
    from gms_mcp.gamemaker_mcp_server import build_server
    from .results import unwrap_call_tool_result

    server = build_server()
    schemas = {t.name: t.input_schema["properties"] for t in await server.list_tools()}
    for index, step in enumerate(json.load(sys.stdin), 1):
        name = step["tool"]
        args = step["arguments"]
        if name not in schemas or set(args) - set(schemas[name]):
            print(index)
            raise SystemExit(1)
        result = unwrap_call_tool_result(await server.call_tool(name, args))
        if not result.get("ok"):
            print(index)
            raise SystemExit(1)


def _run_steps(copy: Path, steps: list[Record], enabled: tuple[str, ...]) -> None:
    home = copy.parent / "home"
    home.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        GM_PROJECT_ROOT=str(copy),
        GMS_MCP_TOOLSETS=",".join(t for t in enabled if t != "changes"),
        GMS_MCP_POST_MUTATION_VERIFY="off",
        GMS_MCP_TELEMETRY="off",
        GMS_MCP_DISABLE_UPDATE_CHECK="1",
    )
    code = "import sys,asyncio;sys.path.insert(0,sys.argv[1]);from gms_mcp.server.changes import worker;asyncio.run(worker())"
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(Path(__file__).resolve().parents[2])],
        cwd=copy,
        env=env,
        input=json.dumps(steps),
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=120,
    )
    if run.returncode:
        index = run.stdout.strip().splitlines()[-1:] or [""]
        step = index[0] if index[0].isdigit() else "validation"
        raise ValueError(f"Preview failed at step {step}. Check the tool arguments and project.")


def preview(
    root: Path, steps: list[Record], enabled: tuple[str, ...], preview_room: str = "", images: list[bytes] | None = None
) -> Record:
    from gms_helpers.snapshot_build import _copy_tree

    if preview_room and "rooms" not in enabled:
        raise ValueError("Enable rooms to request a room preview.")
    if not 1 <= len(steps) <= 32:
        raise ValueError("Provide 1 to 32 edits.")
    batch = []
    for step in steps:
        tool = step.get("tool")
        args = step.get("arguments", {})
        if not isinstance(tool, str) or EDIT_TOOLS.get(tool) not in enabled:
            raise ValueError("Unsupported or disabled edit tool.")
        if (
            set(step) - {"tool", "arguments"}
            or not isinstance(args, dict)
            or set(args) & {"ctx", "project_root", "prefer_cli"}
        ):
            raise ValueError("Use only tool and arguments. The server pins the project and execution mode.")
        if args.get("dry_run") is not None and args["dry_run"] is not False:
            raise ValueError("Omit dry_run. The entire batch runs on a copy.")
        for field in ("source", "source_png", "png"):
            if args.get(field):
                _target(root, args[field])
        batch.append({"tool": tool, "arguments": {**args, **({"dry_run": False} if tool in DRY_RUN_TOOLS else {})}})
    look_again()
    original = _snapshot_state(root)
    with tempfile.TemporaryDirectory(prefix="preview-", dir=_store(root)) as temp:
        copy = Path(temp).resolve() / "project"
        _copy_tree(root, copy)
        before = _snapshot_state(copy)
        _run_steps(copy, batch, enabled)
        paths = {}
        size = 0
        for name in sorted(_changed_project_paths(before, _snapshot_state(copy))):
            if name.startswith(".gms_mcp/"):
                continue
            old, new = _version(_target(root, name)), _version(_target(copy, name))
            if old != new:
                size += sum(len((v or {}).get("data", "")) for v in (old, new))
                if size > MAX_BYTES:
                    raise ValueError("Change exceeds the private history size limit.")
                paths[name] = [old, new]
        look_again()
        if original != _snapshot_state(root):
            raise ValueError("Project changed during preview. Preview again.")
        inputs = set()
        extra = {}
        if preview_room and images is not None:
            from gms_helpers.room_preview import Renderer
            from .results import MAX_INLINE_IMAGE_BYTES

            renderer = Renderer(copy, preview_room, 1280, True)
            extra["room_preview"], png = renderer.render(True, MAX_INLINE_IMAGE_BYTES)
            images.append(png)
            inputs = renderer.inputs
        record = _record(copy, batch, paths, inputs)
        return {"ok": True, "change_id": _save(root, record), "files": _describe(record), **extra}


def restore(root: Path, key: str, action: str, enabled: tuple[str, ...]) -> Record:
    """Runs inside the server's one project transaction, including the index update."""
    record = _load(_store(root), key)
    for tool in record["tools"]:
        if EDIT_TOOLS.get(tool) not in enabled:
            raise ValueError("This change needs an edit tool that is disabled.")
        if blocked := destructive_policy_preflight(tool, {}):
            return blocked
    rows = _index(root)
    row = next((r for r in rows if r["change_id"] == key), None)
    expected = {"apply": None, "undo": "applied", "redo": "undone"}[action]
    if (row and row["state"]) != expected:
        raise ValueError(f"Cannot {action} this change in its current state.")
    changes = []
    conflicts = []
    paths = record["paths"]
    if action != "undo":
        for name, digest in record.get("visual_inputs", {}).items():
            source = _target(root, name)
            if not source.is_file() or _input_hash(source) != digest:
                conflicts.append(name)
    if guard := record.get("gml_guard"):
        from gms_helpers.gml_index.intelligence import reference_guard

        current = reference_guard(root, guard["names"], set(paths))
        saved = guard["versions"]
        conflicts.extend(sorted(p for p in current.keys() | saved.keys() if current.get(p) != saved.get(p)))
    for name, versions in paths.items():
        old, new = versions[::-1] if action == "undo" else versions
        target = _target(root, name)
        if _version(target) != old:
            conflicts.append(name)
        elif not new and old and "data" not in old:
            conflicts.extend(
                p.relative_to(root).as_posix() for p in target.iterdir() if p.relative_to(root).as_posix() not in paths
            )
        changes.append((target, old, new))
    if conflicts:
        return {"ok": False, "error": "Files changed since this version. No edits applied.", "conflicts": conflicts}
    # Empty directories last on removal. Parents first on creation.
    for target, old, new in sorted(changes, key=lambda change: len(change[0].parts) * (-1 if change[2] is None else 1)):
        if _version(target) != old:
            raise ValueError(f"File changed during {action}: {target.relative_to(root).as_posix()}")
        if new is None:
            if "data" in old:
                transactional_unlink(target)
            else:
                transactional_rmdir(target)
        elif "data" in new:
            atomic_write_bytes(target, base64.b64decode(new["data"], validate=True))
        else:
            target.mkdir(mode=new["mode"])
            mark_transaction_path_owned(target)
        if new is not None and stat.S_IMODE(target.stat().st_mode) != new["mode"]:
            target.chmod(new["mode"])
            mark_transaction_path_owned(target)
    if row:
        row["state"] = "undone" if action == "undo" else "applied"
        _save_index(root, rows)
    else:
        _append(root, key, rows)
    return {"ok": True, "change_id": key, "state": "undone" if action == "undo" else "applied", "paths": list(paths)}
