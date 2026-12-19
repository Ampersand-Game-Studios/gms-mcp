"""Project registry tools: the .yyp's resources, folders, included files, configs and audio groups.

Every edit here changes only the lines of the entries involved and keeps GameMaker's own
file layout and ordering, so several agents can register assets in one project without
producing conflicting whole-file rewrites.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Callable, Dict, List

from ..mcp_types import Context
from ..project import _resolve_project_directory

_LOG = logging.getLogger(__name__)
_DEFAULT_PROJECT_CHECK_TIMEOUT_SECONDS = 240.0
_DEFAULT_HEARTBEAT_SECONDS = 5.0


def _heartbeat_interval() -> float:
    raw = os.environ.get("GMS_MCP_PROGRESS_HEARTBEAT_SECONDS", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_HEARTBEAT_SECONDS


def _project_check_timeout(explicit: int | float | None) -> float:
    if explicit is not None and float(explicit) > 0:
        return float(explicit)
    raw = os.environ.get("GMS_MCP_PROJECT_CHECK_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_PROJECT_CHECK_TIMEOUT_SECONDS


async def _report_progress_safe(
    ctx: Any | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    if ctx is None:
        return
    report = getattr(ctx, "report_progress", None)
    if not callable(report):
        return
    try:
        maybe_coro = report(progress, total, message)
        if asyncio.iscoroutine(maybe_coro):
            await asyncio.wait_for(maybe_coro, timeout=1.0)
    except Exception:  # noqa: BLE001 - never let progress notifications break or deadlock a tool
        pass


async def _run_with_heartbeat(
    ctx: Any | None,
    tool_name: str,
    work: Callable[[Callable[[str, int, int], None]], Dict[str, Any]],
    *,
    timeout_seconds: float | None = None,
) -> Dict[str, Any]:
    """Run blocking registry work off the event loop while emitting MCP progress heartbeats."""
    started = time.monotonic()
    state: dict[str, Any] = {"stage": f"Starting {tool_name}", "done": 0, "total": 1, "version": 0}

    def on_progress(stage: str, done: int, total: int) -> None:
        state["stage"] = stage
        state["done"] = done
        state["total"] = max(total, 1)
        state["version"] += 1

    worker = asyncio.create_task(asyncio.to_thread(work, on_progress))
    interval = _heartbeat_interval()
    last_version = -1
    await _report_progress_safe(ctx, 0, 1, f"{tool_name}: starting")

    try:
        while not worker.done():
            elapsed = time.monotonic() - started
            if timeout_seconds is not None and timeout_seconds > 0 and elapsed >= timeout_seconds:
                _LOG.warning("%s timed out after %.1fs at stage '%s'", tool_name, elapsed, state["stage"])
                return {
                    "ok": False,
                    "tool": tool_name,
                    "status": "TIMED_OUT",
                    "error": (
                        f"{tool_name} exceeded {int(timeout_seconds)}s without completing "
                        f"(last stage: {state['stage']})."
                    ),
                    "error_type": "TimeoutError",
                    "last_stage": state["stage"],
                    "elapsed_seconds": round(elapsed, 1),
                }
            wait_for = interval
            if timeout_seconds is not None and timeout_seconds > 0:
                wait_for = min(wait_for, max(0.05, timeout_seconds - elapsed))
            done_set, _ = await asyncio.wait({worker}, timeout=wait_for)
            if done_set:
                break
            elapsed = time.monotonic() - started
            stage = str(state["stage"])
            done = int(state["done"])
            total = int(state["total"])
            version = int(state["version"])
            msg = f"{tool_name}: {stage} ({elapsed:.0f}s elapsed)"
            if version != last_version or elapsed >= interval:
                last_version = version
                _LOG.info("%s", msg)
                await _report_progress_safe(ctx, done, total, msg)
        result = await worker
        await _report_progress_safe(ctx, state["total"], state["total"], f"{tool_name}: complete")
        return result
    except TimeoutError as exc:
        return {
            "ok": False,
            "tool": tool_name,
            "status": "TIMED_OUT",
            "error": str(exc),
            "error_type": "TimeoutError",
            "last_stage": state["stage"],
            "elapsed_seconds": round(time.monotonic() - started, 1),
        }


def _failure(tool: str, exc: Exception) -> Dict[str, Any]:
    return {"ok": False, "tool": tool, "error": str(exc), "error_type": type(exc).__name__}


def _guard(tool: str, operation: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """Turn an explained refusal into a normal failed result instead of a server traceback."""
    from gms_helpers.exceptions import GMSError

    try:
        return operation()
    except (GMSError, OSError, ValueError) as exc:
        return _failure(tool, exc)


_MAX_LISTED_REFERENCE_ISSUES = 40


def _with_asset_reference_issues(root: Any, report: Dict[str, Any]) -> Dict[str, Any]:
    """Add the problems found inside asset files to the registry report.

    Every change is validated against these, and its result says how many were already there.
    Listing them here gives that count somewhere to be read; they are reported apart from the
    registry problems and do not change `ok`, because a project can build with them.
    """
    from gms_helpers.project_validation import validate_project_after_mutation

    try:
        validation = validate_project_after_mutation(root)
    except Exception:  # noqa: BLE001 - the registry report stands on its own
        return report
    issues = [*validation.errors, *validation.preexisting_errors]
    report["asset_reference_issue_count"] = len(issues)
    report["asset_reference_issues"] = issues[:_MAX_LISTED_REFERENCE_ISSUES]
    if len(issues) > _MAX_LISTED_REFERENCE_ISSUES:
        report["asset_reference_issues_truncated"] = True
    return report


def register_core(mcp: Any, ContextType: Any) -> None:
    """Read-only registry tools that belong to every profile."""
    globals()["Context"] = ContextType

    @mcp.tool()
    async def gm_project_check(
        project_root: str = ".",
        timeout_seconds: int = 0,
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        Check the integrity of the project file (.yyp) without changing anything.

        Run it after adding, renaming or deleting assets by hand, and before a build or commit.
        Reports, each with the tool that fixes it: assets registered but missing or present but
        unregistered (included files too), duplicates, name/file mismatches, unregistered
        folders, assets left at the project root, registry order (GameMaker 2026's Igor can crash
        on a mis-ordered .yyp) and file layout. Emits periodic MCP progress notifications while
        scanning large projects and bounds execution by timeout_seconds (default 240s, or
        GMS_MCP_PROJECT_CHECK_TIMEOUT_SECONDS). ok=false means something breaks the IDE or a
        build; warnings leave ok=true. `asset_reference_issues` (orphaned event files, references
        to missing assets or folders) is reported apart and does not affect ok.
        """
        from gms_helpers.project_config import project_setting
        from gms_helpers.yyp_registry import check_registry

        root = _resolve_project_directory(project_root)
        effective_timeout = _project_check_timeout(timeout_seconds or None)

        def work(on_progress: Callable[[str, int, int], None]) -> Dict[str, Any]:
            report = check_registry(
                root,
                allow_root_assets=project_setting(root, "conventions.allow_root_assets", []),
                progress_callback=on_progress,
                timeout_seconds=effective_timeout,
            )
            return _with_asset_reference_issues(root, report)

        try:
            return await _run_with_heartbeat(ctx, "gm_project_check", work, timeout_seconds=effective_timeout)
        except Exception as exc:  # noqa: BLE001 - reported to the caller with a remedy
            return _failure("gm_project_check", exc)


def register(mcp: Any, ContextType: Any) -> None:
    """Registry listings and mutators (part of the `assets` toolset)."""
    globals()["Context"] = ContextType

    @mcp.tool()
    def gm_included_file_list(prefix: str = "", project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """
        List registered included files (datafiles), optionally only those under `prefix` (e.g. datafiles/data).

        `included_files` maps each folder to the names of its files.
        """
        _ = ctx
        from gms_helpers.dense import by_folder
        from gms_helpers.yyp_registry import list_included_files

        try:
            listed = list_included_files(_resolve_project_directory(project_root), prefix)
            listed["included_files"] = by_folder(listed["included_files"])
            return listed
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_included_file_list", exc)

    @mcp.tool()
    def gm_config_list(project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """List the project's build configurations (Default and its children)."""
        _ = ctx
        from gms_helpers.yyp_registry import list_configs

        try:
            return list_configs(_resolve_project_directory(project_root))
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_config_list", exc)

    @mcp.tool()
    def gm_audio_group_list(project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """List the project's audio groups."""
        _ = ctx
        from gms_helpers.yyp_registry import list_audio_groups

        try:
            return list_audio_groups(_resolve_project_directory(project_root))
        except Exception as exc:  # noqa: BLE001
            return _failure("gm_audio_group_list", exc)

    @mcp.tool()
    def gm_yyp_register(asset_paths: List[str], project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """
        Register existing asset .yy files in the project file.

        Use this after creating an asset by copying another asset's folder (the gm_create_*
        tools register for you). Paths are relative to the folder containing the .yyp, e.g.
        ["scripts/my_script/my_script.yy", "objects/o_thing/o_thing.yy"]. Each .yy must exist,
        have "name"/"%Name" equal to its file name, and point at a registered parent folder.
        Only the new lines are added; nothing else in the .yyp moves.
        """
        _ = ctx
        from gms_helpers.yyp_registry import register_assets

        return _guard("gm_yyp_register", lambda: register_assets(_resolve_project_directory(project_root), asset_paths))

    @mcp.tool()
    def gm_yyp_unregister(
        asset_paths: List[str], project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Remove asset registrations from the project file. The files stay on disk.

        Use gm_safe_delete to delete an asset completely (it checks references first). Use
        this only to detach files you are about to remove or re-register yourself.
        """
        _ = ctx
        from gms_helpers.yyp_registry import unregister_assets

        return _guard(
            "gm_yyp_unregister", lambda: unregister_assets(_resolve_project_directory(project_root), asset_paths)
        )

    @mcp.tool()
    def gm_yyp_normalize_order(project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """
        Re-sort the project file's resources, folders and included files into the GameMaker 2026 IDE order.

        Only needed when gm_project_check reports an `unordered` or `non_native_layout` warning
        (another tool or a merge shuffled the file). It rewrites many lines once; tell anyone
        else editing the project before you run it.
        """
        _ = ctx
        from gms_helpers.yyp_registry import normalize_order

        return _guard("gm_yyp_normalize_order", lambda: normalize_order(_resolve_project_directory(project_root)))

    @mcp.tool()
    def gm_asset_move(
        asset_path: str, parent_path: str, project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Move an asset to another asset-browser folder.

        asset_path is the asset's .yy path (e.g. "scripts/foo/foo.yy"); parent_path is the
        destination folder path as registered in the project (e.g. "folders/Game/Actors.yy").
        Files on disk do not move: GameMaker folders are logical.
        """
        _ = ctx
        from gms_helpers.yyp_registry import move_asset

        return _guard(
            "gm_asset_move", lambda: move_asset(_resolve_project_directory(project_root), asset_path, parent_path)
        )

    @mcp.tool()
    async def gm_included_file_add(
        paths: List[str],
        copy_to_mask: int | None = None,
        project_root: str = ".",
        ctx: Context | None = None,
    ) -> Dict[str, Any]:
        """
        Register files under datafiles/ as included files so they ship with the game.

        Write the file to disk first, then pass its path (e.g. "datafiles/data/items/sword.json").
        A directory path registers every file below it. Already-registered files are skipped,
        so the call is safe to repeat. copy_to_mask is GameMaker's platform mask (-1 = all
        platforms, the default taken from the project's existing entries). Emits periodic MCP
        progress notifications on large batches so clients see live progress.
        """
        from gms_helpers.exceptions import GMSError
        from gms_helpers.yyp_registry import add_included_files

        root = _resolve_project_directory(project_root)

        def work(on_progress: Callable[[str, int, int], None]) -> Dict[str, Any]:
            return add_included_files(
                root,
                paths,
                copy_to_mask=copy_to_mask,
                progress_callback=on_progress,
            )

        try:
            return await _run_with_heartbeat(ctx, "gm_included_file_add", work)
        except (GMSError, OSError, ValueError) as exc:
            return _failure("gm_included_file_add", exc)

    @mcp.tool()
    def gm_included_file_remove(
        paths: List[str], project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """
        Unregister included files (a directory path unregisters everything below it).

        The files stay on disk; delete them yourself if they are no longer wanted.
        """
        _ = ctx
        from gms_helpers.yyp_registry import remove_included_files

        return _guard(
            "gm_included_file_remove", lambda: remove_included_files(_resolve_project_directory(project_root), paths)
        )

    @mcp.tool()
    def gm_config_add(
        name: str, parent: str = "Default", project_root: str = ".", ctx: Context | None = None
    ) -> Dict[str, Any]:
        """Add a build configuration under `parent` (the root configuration is "Default")."""
        _ = ctx
        from gms_helpers.yyp_registry import add_config

        return _guard("gm_config_add", lambda: add_config(_resolve_project_directory(project_root), name, parent))

    @mcp.tool()
    def gm_audio_group_create(name: str, project_root: str = ".", ctx: Context | None = None) -> Dict[str, Any]:
        """Add an audio group (same settings as the project's first group). Assign sounds by editing their audioGroupId."""
        _ = ctx
        from gms_helpers.yyp_registry import add_audio_group

        return _guard("gm_audio_group_create", lambda: add_audio_group(_resolve_project_directory(project_root), name))
