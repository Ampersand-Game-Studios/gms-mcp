# GMS MCP Term List

Use one consistent name for each product concept across docs, CLI output, MCP tool descriptions, prompts, and UI copy.

## Product and executables

| Concept | Use | Do not use |
| --- | --- | --- |
| Product name | **GMS MCP** | GameMaker MCP, GameMaker Studio MCP tools, GMS Tools |
| Python package (PyPI / `pipx` / `uv`) | `gms-mcp` | `gms_mcp` (except Python import paths) |
| MCP server executable | `gms-mcp` | GMS server, MCP daemon |
| Setup and diagnostics installer | `gms-mcp-init` | init wizard script, setup helper |
| Terminal CLI executable | `gms` | GMS Tools, gms-cli |
| Maintainer macOS menu bar app | **GMS MCP Menu** (repo: `gms-mcp-menu`) | menu widget, stats bar |

## MCP server concepts

| Concept | Use | Notes |
| --- | --- | --- |
| Read-only profile | `safe` | Default for canonical client setup; read-only core tools only. |
| Standard profile | `standard` | Core toolset including write and build workflows. |
| Full profile | `full` | Core plus all optional toolsets (except separately gated opt-ins like `resourcetool`). |
| Optional tool groups | **toolsets** (`assets`, `bridge`, `docs`, `events`, `live-reload`, `maintenance`, `map`, `resourcetool`, `rooms`, `runtime`, `texture-groups`) | Do not call them "plugins" or "modules" in user-facing copy. |
| Local server transport | **stdio** (default) or **Streamable HTTP** (loopback only) | Do not describe HTTP mode as a remote or multi-user server. |
| Live TCP runtime channel | **bridge** (installed asset: `__mcp_bridge`, logger: `__mcp_log()`) | Never call it "hot reload". |
| Isolated compile/test flow | **snapshot compile** / **snapshot test** | Refers to `gm_snapshot_compile` and `gm_test_run` in throwaway working copies. |
| Managed game launch | **managed run session** (`gm_run`, `gm_run_logs`, `gm_run_stop`) | — |
| Project dashboard UI | **project dashboard** (`gm_project_dashboard`) | — |

## GameMaker and third-party names

| Concept | Use | Do not use |
| --- | --- | --- |
| Engine / IDE | **GameMaker** | GameMaker Studio, GMS2 (except literal legacy file/folder names like `GameMakerStudio2`) |
| Project manifest | `.yyp` file | project config |
| Asset metadata file | `.yy` file | asset JSON |
| Scripting language | **GML** | GameMaker Script |
| Build tool | **Igor** | GM compiler CLI |
| Compilation targets | **VM**, **YYC**, **GMRT** | — |
| Supported AI clients | **Cursor**, **Codex**, **Claude Code**, **Claude Desktop**, **Antigravity**, **VS Code**, **Windsurf**, **OpenClaw** | Use exact capitalisation; do not invent unofficial brand variants. |
