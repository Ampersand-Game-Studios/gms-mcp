from __future__ import annotations

import json

from mcp.server.apps import Apps, ResourceCsp
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from .project import ProjectAccessError, ProjectAccessPolicy
from . import results as _results
from .results import mcp_tool_result, public_mcp_result


_DASHBOARD_URI = "ui://gms-mcp/project-dashboard.html"

# Singular and plural card labels for the asset type keys get_project_stats counts.
_TYPE_LABELS = {
    "animcurve": ("Animation curve", "Animation curves"),
    "extension": ("Extension", "Extensions"),
    "folder": ("Folder", "Folders"),
    "font": ("Font", "Fonts"),
    "includedfile": ("Included file", "Included files"),
    "note": ("Note", "Notes"),
    "object": ("Object", "Objects"),
    "particlesystem": ("Particle system", "Particle systems"),
    "path": ("Path", "Paths"),
    "room": ("Room", "Rooms"),
    "script": ("Script", "Scripts"),
    "sequence": ("Sequence", "Sequences"),
    "shader": ("Shader", "Shaders"),
    "sound": ("Sound", "Sounds"),
    "sprite": ("Sprite", "Sprites"),
    "tileset": ("Tile set", "Tile sets"),
    "timeline": ("Timeline", "Timelines"),
}


def _plural(count: int, singular: str, plural: str) -> str:
    return singular if count == 1 else plural


def _type_label(type_key: str, count: int) -> str:
    singular, plural = _TYPE_LABELS.get(type_key, (type_key.capitalize(), type_key.capitalize()))
    return _plural(count, singular, plural)


def _dashboard_cards(payload: dict) -> list[dict]:
    """Labelled count cards: assets and folders first, then each asset type by label."""
    cards = [
        {"label": _plural(count, singular, plural), "count": count}
        for key, singular, plural in (
            ("total_resources", "Asset", "Assets"),
            ("total_folders", "Folder", "Folders"),
        )
        if isinstance(count := payload.get(key), int)
    ]
    by_type = payload.get("counts_by_type")
    if isinstance(by_type, dict):
        type_cards = [
            {"label": _type_label(key, count), "count": count}
            for key, count in by_type.items()
            if isinstance(count, int)
        ]
        cards.extend(sorted(type_cards, key=lambda card: card["label"]))
    return cards


_DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>GameMaker project dashboard</title>
  <style>
    :root { color-scheme: light dark; font-family: ui-sans-serif, system-ui, sans-serif; }
    html { background: transparent; }
    body { margin: 0; padding: 16px; background: var(--color-background-primary, transparent); color: var(--color-text-primary, CanvasText); transition: opacity .16s ease; }
    body[data-ready="false"] { opacity: 0; }
    header { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
    h1 { margin: 0; font-size: 1.05rem; }
    #status { color: var(--color-text-secondary, color-mix(in srgb, var(--color-text-primary, CanvasText) 78%, var(--color-background-primary, Canvas))); font-size: .8rem; min-height: 1.2em; }
    #summary { margin: 12px 0; font-size: .92rem; }
    #counts { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 8px; }
    .card { border: 1px solid color-mix(in srgb, var(--color-text-primary, CanvasText) 20%, transparent); border-radius: 10px; padding: 10px; background: color-mix(in srgb, var(--color-text-primary, CanvasText) 6%, transparent); transition: opacity .16s ease, transform .16s ease; }
    .value { display: block; font-size: 1.25rem; font-weight: 650; font-variant-numeric: tabular-nums; }
    .label { display: block; margin-top: 2px; color: var(--color-text-secondary, color-mix(in srgb, var(--color-text-primary, CanvasText) 78%, var(--color-background-primary, Canvas))); font-size: .75rem; overflow-wrap: anywhere; }
    @media (prefers-reduced-motion: reduce) {
      body, .card { transition: none; }
    }
  </style>
</head>
<body data-ready="false">
  <header><h1 id="title">GameMaker project</h1><span id="status"></span></header>
  <p id="summary">Waiting for project data.</p>
  <section id="counts" aria-live="polite"></section>
  <script>
    (() => {
      const status = document.getElementById("status");
      const title = document.getElementById("title");
      const summary = document.getElementById("summary");
      const counts = document.getElementById("counts");
      const initializeId = "gms-dashboard-initialize";

      let reportedSize = null;
      let revealed = false;

      function reveal() {
        if (revealed) return;
        revealed = true;
        document.body.dataset.ready = "true";
      }
      function send(message) { window.parent.postMessage(message, "*"); }
      function reportSize() {
        const html = document.documentElement;
        const previousHeight = html.style.height;
        html.style.height = "max-content";
        const height = Math.ceil(html.getBoundingClientRect().height);
        html.style.height = previousHeight;
        const width = Math.ceil(window.innerWidth);
        if (reportedSize && reportedSize.width === width && reportedSize.height === height) return;
        reportedSize = { width, height };
        send({ jsonrpc: "2.0", method: "ui/notifications/size-changed", params: { width, height } });
      }
      function watchSize() {
        if (typeof ResizeObserver === "function") {
          const observer = new ResizeObserver(() => requestAnimationFrame(reportSize));
          observer.observe(document.documentElement);
          observer.observe(document.body);
        }
        reportSize();
      }
      function applyHostContext(context) {
        if (context && context.theme) document.documentElement.style.colorScheme = context.theme;
        const vars = context && context.styles && context.styles.variables;
        if (vars && typeof vars === "object") {
          for (const [key, value] of Object.entries(vars)) {
            if (typeof key === "string" && key.startsWith("--") && typeof value === "string") {
              document.documentElement.style.setProperty(key, value);
            }
          }
        }
        reveal();
      }
      function toolPayload(result) {
        if (result && result.structuredContent) return result.structuredContent.result;
        const text = result && Array.isArray(result.content)
          ? result.content.find((item) => item && item.type === "text")?.text
          : null;
        if (!text) return null;
        try { return JSON.parse(text); } catch (_) { return null; }
      }
      function render(result) {
        reveal();
        const payload = toolPayload(result);
        if (!payload) { status.textContent = "Unavailable"; summary.textContent = "Project data was unavailable."; return; }
        title.textContent = payload.project_name || "GameMaker project";
        summary.textContent = payload.summary || "";
        counts.replaceChildren();
        (Array.isArray(payload.cards) ? payload.cards : []).forEach(({ label, count }) => {
          const card = document.createElement("div");
          card.className = "card";
          const number = document.createElement("span");
          number.className = "value";
          number.textContent = String(count);
          const name = document.createElement("span");
          name.className = "label";
          name.textContent = label;
          card.append(number, name);
          counts.append(card);
        });
        status.textContent = payload.ok === false ? "Unavailable" : "";
      }

      if (window.parent === window) {
        reveal();
      } else {
        setTimeout(reveal, 2500);
      }

      window.addEventListener("message", (event) => {
        if (event.source !== window.parent || !event.data || event.data.jsonrpc !== "2.0") return;
        const message = event.data;
        if (message.id === initializeId && message.result) {
          applyHostContext(message.result.hostContext);
          send({ jsonrpc: "2.0", method: "ui/notifications/initialized", params: {} });
          watchSize();
        } else if (message.method === "ui/notifications/tool-result") {
          render(message.params);
          reportSize();
        } else if (message.method === "ui/notifications/host-context-changed") {
          applyHostContext(message.params);
        } else if (message.method === "ui/resource-teardown" && message.id !== undefined) {
          send({ jsonrpc: "2.0", id: message.id, result: {} });
        }
      });

      send({
        jsonrpc: "2.0",
        id: initializeId,
        method: "ui/initialize",
        params: {
          appInfo: { name: "gms-mcp-project-dashboard", version: "1.0.0" },
          appCapabilities: { availableDisplayModes: ["inline", "fullscreen"] },
          protocolVersion: "2026-01-26"
        }
      });
    })();
  </script>
</body>
</html>"""


def create_project_dashboard_app(
    project_access_policy: ProjectAccessPolicy,
    expose_host_diagnostics: bool,
) -> Apps:
    """Create the read-only MCP Apps project dashboard extension."""
    apps = Apps()

    @apps.tool(
        resource_uri=_DASHBOARD_URI,
        visibility=["model", "app"],
        name="gm_project_dashboard",
        title="GameMaker project dashboard",
        description="Show a read-only dashboard summarizing the active GameMaker project.",
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True),
    )
    def gm_project_dashboard() -> CallToolResult:
        try:
            project_directory = project_access_policy.authorize(".", reading=True)
            from gms_helpers.introspection import get_project_stats

            stats = get_project_stats(project_directory)
            project_files = sorted(project_directory.glob("*.yyp"))
            project_name = project_files[0].stem if project_files else "GameMaker project"
            payload = public_mcp_result(
                {
                    "ok": "error" not in stats,
                    "project_name": project_name,
                    **stats,
                },
                project_root=project_directory,
                expose_host_diagnostics=expose_host_diagnostics,
            )
        except ProjectAccessError:
            return mcp_tool_result(
                {
                    "ok": False,
                    "tool": "gm_project_dashboard",
                    "error": "Project access denied.",
                    "error_type": "ProjectAccessError",
                },
                project_root=project_access_policy.project_root,
                expose_host_diagnostics=expose_host_diagnostics,
            )
        except Exception:
            return mcp_tool_result(
                {
                    "ok": False,
                    "tool": "gm_project_dashboard",
                    "error": "Internal tool error; host details were withheld.",
                    "error_type": "InternalToolError",
                },
                project_root=project_access_policy.project_root,
                expose_host_diagnostics=False,
            )
        total = int(payload.get("total_resources", 0)) if isinstance(payload, dict) else 0
        summary = (
            f"{project_name} contains {total} project {_plural(total, 'asset', 'assets')}."
            if isinstance(payload, dict) and payload.get("ok")
            else f"Project statistics are unavailable for {project_name}."
        )
        if isinstance(payload, dict):
            payload["summary"] = summary
            payload["cards"] = _dashboard_cards(payload)
            if payload.get("ok") is False:
                # It is built here, not by mcp_tool_result, so it gets the failure code every other tool's has.
                payload.setdefault("error_code", "tool_failed")
        observer = _results.result_observer
        if observer is not None:
            observer("gm_project_dashboard", payload)
        return CallToolResult(
            content=[TextContent(type="text", text=summary + "\n" + json.dumps(payload, sort_keys=True))],
            # Under `result`, like every other tool's, so one shape and one listed schema fit them all.
            structured_content={"result": payload},
            is_error=bool(isinstance(payload, dict) and payload.get("ok") is False),
        )

    apps.add_html_resource(
        _DASHBOARD_URI,
        _DASHBOARD_HTML,
        name="gm_project_dashboard_ui",
        title="GameMaker project dashboard",
        description="Self-contained read-only GameMaker project summary dashboard.",
        csp=ResourceCsp(),
        prefers_border=True,
    )
    return apps
