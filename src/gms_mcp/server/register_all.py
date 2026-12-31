from __future__ import annotations

import importlib
import os
from typing import Any, Callable

from gms_helpers.operation_policy import read_only_mode_enabled

from . import prompts, resources
from .project import ProjectAccessPolicy
from .resolution import ResolutionRuntime
from .tools import (
    capabilities,
    code_intel,
    introspection,
    project_health,
    project_registry,
    runner,
    snapshot,
    verification,
    workflow,
)


class ServerConfigurationError(ValueError):
    """The server environment asks for an unsupported configuration."""


# Optional toolsets are imported lazily only when enabled via GMS_MCP_TOOLSETS
# so default startup stays fast and never times out MCP initialize / tools/list.
_OPTIONAL_TOOLSETS: dict[str, str] = {
    "assets": "asset_creation",
    "bridge": "bridge",
    "changes": "changes",
    "docs": "docs",
    "events": "events",
    "gml": "gml",
    "live-reload": "live_reload",
    "maintenance": "maintenance",
    "map": "map",
    "rooms": "rooms",
    "resourcetool": "resourcetool",
    "runtime": "runtime",
    "texture-groups": "texture_groups",
}


def _load_tool_module(module_name: str) -> Any:
    return importlib.import_module(f".tools.{module_name}", package=__package__)


def enabled_toolsets() -> tuple[str, ...]:
    """Return the deterministic MCP toolsets enabled for this server process."""
    raw = os.environ.get("GMS_MCP_TOOLSETS", "core").strip().lower()
    requested = {token.strip().replace("_", "-") for token in raw.replace(";", ",").split(",") if token.strip()}
    if not requested or requested == {"core"}:
        return ("core",)
    if "all" in requested:
        return ("core", *sorted(_OPTIONAL_TOOLSETS))
    unknown = requested - {"core", *_OPTIONAL_TOOLSETS}
    if unknown:
        supported = ", ".join(("core", *_OPTIONAL_TOOLSETS, "all"))
        raise ServerConfigurationError(
            f"Unknown GMS_MCP_TOOLSETS value(s): {', '.join(sorted(unknown))}. Supported: {supported}"
        )
    return ("core", *sorted(requested - {"core"}))


def optional_toolsets() -> tuple[str, ...]:
    """Return every optional toolset name in a stable order."""
    return tuple(sorted(_OPTIONAL_TOOLSETS))


def register_all(
    mcp: Any,
    Context: Any,
    *,
    project_access_policy: ProjectAccessPolicy,
    expose_host_diagnostics: bool,
    resolution_runtime: ResolutionRuntime,
    mutation_scope: Callable[[], Any] | None = None,
) -> None:
    toolsets = enabled_toolsets()
    read_only = read_only_mode_enabled()
    if read_only and toolsets != ("core",):
        raise ServerConfigurationError("GMS_MCP_READ_ONLY only supports GMS_MCP_TOOLSETS=core.")
    capabilities.register(mcp, Context, enabled=toolsets, optional=optional_toolsets())
    project_health.register(mcp, Context)
    runner.register(mcp, Context, read_only=read_only, mutation_scope=mutation_scope)
    snapshot.register(mcp, Context, read_only=read_only)
    project_registry.register_core(mcp, Context)
    verification.register(mcp, Context, read_only=read_only)
    if not read_only:
        workflow.register(mcp, Context, resolution_runtime)
    introspection.register(mcp, Context)
    code_intel.register(mcp, Context, read_only=read_only)
    for toolset in toolsets:
        module_name = _OPTIONAL_TOOLSETS.get(toolset)
        if module_name is not None:
            module = _load_tool_module(module_name)
            if module_name in {"asset_creation", "rooms", "texture_groups"}:
                module.register(mcp, Context, resolution_runtime)
                if module_name == "asset_creation":
                    project_registry.register(mcp, Context)
            elif module_name == "resourcetool":
                module.register(mcp, Context, project_access_policy=project_access_policy)
            else:
                module.register(mcp, Context)
                if module_name == "bridge":
                    _load_tool_module("live_game").register(mcp, Context)
    prompts.register(mcp, enabled_toolsets=toolsets, read_only=read_only)
    resources.register(
        mcp,
        project_access_policy=project_access_policy,
        expose_host_diagnostics=expose_host_diagnostics,
    )
