<p align="center"><img src="https://raw.githubusercontent.com/Ampersand-Game-Studios/gms-mcp/main/documentation/assets/gms-mcp-icon.png" alt="GMS MCP icon" width="128" height="128"></p>

# GMS MCP

**Give your AI assistant tools to understand, edit, build, and interact with your GameMaker game.**

[![PyPI version](https://img.shields.io/pypi/v/gms-mcp)](https://pypi.org/project/gms-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/gms-mcp)](https://pypi.org/project/gms-mcp/)
[![CI](https://github.com/Ampersand-Game-Studios/gms-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Ampersand-Game-Studios/gms-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/LICENSE)

GMS MCP connects an MCP-capable AI client to a local GameMaker project. It gives the assistant structured operations for GameMaker assets and metadata, code navigation, project diagnostics, and Igor builds. An optional TCP bridge lets it send supported commands to a running game and read instrumented game logs.

Use it from Cursor, Codex, Claude Code, or another compatible client. Prefer the terminal? The package also includes the `gms` CLI; no AI client is required for CLI operations.

GMS MCP is an independent, open-source project by Ampersand Game Studios, not an official GameMaker product. It is a **game-development tool**, not a project-management or social-media service.

[Quick start](#quick-start) · [Capabilities](#what-you-can-do) · [Example workflows](#try-it-with-your-assistant) · [Safety and privacy](#safety-and-privacy) · [Troubleshooting](#troubleshooting) · [Documentation](#documentation)

## What you can do

| Task | How GMS MCP helps |
| --- | --- |
| Understand an unfamiliar project | Inspect assets, rooms, events, and metadata; find GML definitions and references; explore the project index and asset dependency graph. |
| Create and change game content | Create GameMaker assets, manage object events, place room instances, edit room layers, and organize audio/texture resources. |
| Inspect and edit tilemaps | Query cells and connected clusters, patch tile layers with previews and transaction rollback, and validate compressed tile data and tileset indices. Enable the optional `map` toolset; see [Map tools](documentation/MAP.md). |
| Refactor and maintain a project | Use reference-aware rename/delete workflows, check naming and resource integrity, and find orphaned or missing references. |
| Build and run | Compile and launch through GameMaker's Igor toolchain; select and pin installed runtimes; inspect and stop managed run sessions. |
| Build and test in isolation | Compile and run a throwaway snapshot (the working tree, or a git revision plus only your files), inject a test script, and get a pass/fail verdict with screenshots; Igor's random loader crash is retried. |
| Interact with a running game | Start a live session, send bridge commands (`state`, `console`, `screenshot`, `log_tail`), read the game log, or install the optional `__mcp_bridge` endpoint and collect logs emitted through `__mcp_log()`. |
| Share one project between several agents | Minimal-diff `.yyp` edits in GameMaker's own layout, bounded build slots and per-project runtime leases, and commits that contain only your registrations. |
| Give the assistant reusable context | Expose MCP tools, project resources, five workflow prompts, and a project dashboard with optional MCP Apps rendering. |

Availability depends on the selected [tool profile](#enable-editing-and-additional-tools), client capabilities, and installed GameMaker toolchain. The bridge is not a GML hot-reload system, and GMS MCP does not provide automatic synchronization with the GameMaker IDE.

## Quick start

### 1. Install

You need **Python 3.11 or newer**, a GameMaker project containing a `.yyp` file, and an MCP-capable client. Building and running also require an installed GameMaker runtime, the appropriate licence/access credentials, and any target-specific SDKs. Project inspection does not require the GameMaker IDE to be running.

With [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html) installed:

```bash
pipx install gms-mcp
```

The package installs three commands:

| Command | Purpose |
| --- | --- |
| `gms-mcp` | Start the MCP server or run connection/environment diagnostics. |
| `gms-mcp-init` | Generate client configuration and check setup. |
| `gms` | Run GameMaker project operations directly from the terminal. |

### 2. Connect your client

Run this from the game folder and choose Codex, Cursor or Claude Code.

```bash
gms-mcp setup
```

Setup finds the GameMaker project, asks you to choose if there are several, and configures read-only access in the folder containing the `.yyp`. Open that folder in your client. To skip the menu, use `gms-mcp setup codex`, `gms-mcp setup cursor` or `gms-mcp setup claude-code`. Add `--dry-run` to preview without writing. Only approve a server in a workspace you trust.

### 3. Verify the connection

Reconnect as instructed and send the printed prompt in the client. It calls `gm_project_info` with a setup code. **Wait for `setup.ok` to be true** and check the game name. The server compares the selected game file, the client name reported over MCP and the active tool profile. The code is a diagnostic label, not a password or permission grant.

If the tool is missing, run `gms-mcp doctor --client cursor` (or substitute `codex` or `claude-code`). Check for an old server entry, a disabled server or a project that still needs approval. After moving the project or changing the installation, repeat setup and reconnect.

### 4. Try a reversible edit

Commit or back up your game first. Run `gms-mcp setup cursor --edit` with your chosen client. This enables core edits, builds and the assets toolset. Reconnect and send the **new** prompt. The client checks access, creates one uniquely named script, reads it back and previews deletion. Approve undo only for that script with no dependencies. Repeating setup without `--edit` and reconnecting restores read-only access. It does not undo changes.

### Other setup options

For explicit scopes, custom server names or other clients, use `gms-mcp-init`. For example:

```bash
gms-mcp-init --client cursor --scope workspace --action app-setup
gms-mcp-init --client codex --scope workspace --action app-setup --config-path .codex/config.toml
gms-mcp-init --client claude-code --scope workspace --action app-setup
```

**Codex:** workspace setup writes `.codex/config.toml`, the project-scoped configuration Codex loads for **trusted projects**; no separate registration is needed. Codex does not read `.codex/mcp.toml`, which earlier releases wrote: `check` reports it, and running setup again writes the supported file. Review existing configuration before merging, and only trust projects you recognize. See [OpenAI's MCP configuration guide](https://developers.openai.com/codex/mcp/).

Other installer targets include `antigravity` (alias `gemini`), `vscode`, `windsurf`, `openclaw`, and `generic`. Some targets generate configuration for you to import rather than activating a native client connection automatically. The `claude-desktop` target uses `--scope global` and generates a plugin bundle. Check the [compatibility matrix](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/COMPATIBILITY_MATRIX.md) for supported scopes and the [client guide](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/CLIENT_SUPPORT_MATRIX.md) for capability limits.

For a manually configured client, run `gms-mcp doctor --project` and ask the client to call `gm_capabilities` and `gm_project_info` to check the game and available tools. Missing runtime or licence checks affect builds and need not prevent inspection.

## Enable editing and additional tools

Start read-only to check the project boundary, then choose the access you need:

| Profile | Access |
| --- | --- |
| `safe` (default for canonical setup) | Read-only core tools. Project mutators and compile/run actions are omitted. |
| `standard` | Complete core toolset, including mutation and build workflows. |
| `full` | Core plus all optional toolsets. Separately gated integrations still require their own configuration. |

To enable editing and the wider tool catalogue:

```bash
# Cursor
gms-mcp-init --client cursor --scope workspace --action app-setup --profile full

# Codex
gms-mcp-init --client codex --scope workspace --action app-setup --config-path .codex/config.toml --profile full

# Claude Code
gms-mcp-init --client claude-code --scope workspace --action app-setup --profile full
```

Use your chosen client and supported scope instead of `cursor`/`workspace` where appropriate. **`standard` and `full` allow writes and do not require every mutation to be a dry run.** Destructive MCP tools (`gm_safe_delete`, `gm_room_ops_delete`, `gm_maintenance_prune_missing`, `gm_maintenance_dedupe_resources`, `gm_room_tilemap_patch` and the texture-group writers) preview by default; pass `dry_run=false` to apply. Commit or back up your game first, avoid concurrent IDE edits, and restart the MCP connection after changing a profile. These profiles configure the MCP server, not the permissions of the standalone `gms` CLI or your AI client's other tools.

To expose selected domains instead of everything:

```bash
gms-mcp-init --client cursor --scope workspace --action app-setup --profile standard --toolsets core,assets,events,rooms,changes,gml
```

Optional domains: `assets`, `bridge`, `changes`, `docs`, `events`, `gml`, `live-reload`, `maintenance`, `map`, `resourcetool`, `rooms`, `runtime`, and `texture-groups`. Call `gm_capabilities` to see what is actually enabled. `safe` accepts only the read-only core surface; it cannot be combined with extra toolsets.

### Preview and undo edits

Enable `rooms` to see a room as a PNG, move existing instances and set camera framing or follow targets. Enable `assets` to adjust sprite origins and collision bounds. With `changes` enabled too, pass `preview_room` to `gm_change_preview` to inspect a proposed layout before applying it. See [visual editing](documentation/CONFIGURATION.md#visual-editing) for a complete example.

Enable `gml` to read or edit one function, trace calls across scripts and events, check for possible mistakes and rename project symbols. Edits preview by default. Enable `changes` too to review and undo a whole refactor. See [GML tools](documentation/CONFIGURATION.md#gml-tools) for an example and limits.

Enable `changes` with the editing tools you need, then restart the connection. Ask your assistant to preview creating an object, adding a Step event and placing it in a room. Review the file list and diffs before asking it to apply the batch. You can undo or redo the whole batch by its change ID after reconnecting.

`gm_change_tools` lists the reversible edits available in this session. `gm_change_history` lists recent batches and individual supported edits. File versions stay on this machine. A conflicting edit stops the entire operation. See [reversible edits](documentation/CONFIGURATION.md#reversible-edits) for an example, storage limits and recovery.

## Try it with your assistant

These are example requests, not claims that an AI will complete every task correctly. Inspect the resulting changes and verification results.

**Understand the game** (available with `safe`):

> Inspect this project. Explain the startup room, main objects, and their relationships. Identify missing asset references without changing files.

**Add a feature** (enable `full` or the relevant editing domains):

> Add a collectible coin object using the existing project conventions. Put it in the correct asset folder, add its events, place one in the startup room, then validate the changes and compile. Report any remaining errors.

**Refactor with context** (requires editing access):

> Find every reference to `obj_enemy`. Preview a rename to `obj_enemy_basic`, explain what will change, and wait for my approval before applying it. Validate the project afterwards.

**Investigate a running game** (requires `bridge`, build access, and bridge setup):

> Check the bridge setup, run the game with the bridge enabled, verify the connection with a ping, and inspect recent instrumented logs. Stop the managed run when finished.

Clients that expose MCP prompts can also use `create-feature`, `diagnose-project`, `safe-refactor`, `compile-fix-retry`, and `inspect-live-game`. Fetching a prompt does not execute tools or modify the project; its instructions adapt to the active profile.

## Playtest a game

On macOS, enable the `bridge` toolset and use `gm_playtest` to drive a temporary VM build with keyboard, mouse and gamepad input. Record a focused playthrough or describe a sequence of controls, check the room or player state and capture a motion clip. Replay the same scenario after a fix. See [autonomous playtesting](documentation/BRIDGE.md#autonomous-playtesting) for a complete example and supported input polling functions.

## Work with a running game

The optional bridge connects the MCP server to GML code inside your game over local TCP. Use it for supported runtime commands and instrumented logging, not arbitrary code hot reload.

For a **temporary debug run** on macOS, enable the `bridge` toolset and build access. Call `gm_game_start(debug=true)` with the VM runtime. The bridge and Step/Draw timers live only in the copy. Once connected, use `gm_game_instances` to find an instance ID, `gm_game_watch` to follow specific variables across frames, and `gm_game_profile` to rank expensive events. Finish with `gm_game_stop`. See the [live debugging examples](documentation/BRIDGE.md#live-debugging).

For a **working-tree run** with the installed bridge, follow these steps.

1. Enable the `bridge` toolset and editing/build access.
2. Install the bridge assets and ensure a `__mcp_bridge` instance is created in the startup room. `gm_bridge_enable_one_shot` combines asset installation and room placement; `gm_bridge_install` alone does not place an instance.
3. Check the platform requirements in the [bridge guide](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/BRIDGE.md). Windows networking may require changing the GameMaker sandbox option; understand that change before applying it.
4. Run with `gm_run(background=true, enable_bridge=true)`, check `gm_bridge_status`, then send `ping` through `gm_run_command`.
5. Read `gm_run_logs` and stop the managed session with `gm_run_stop` when done.

Bridge logs come from `__mcp_log(...)`; they are **not** a scrape of every `show_debug_message(...)` or IDE console message. Only one game should use the bridge port at a time. Treat the bridge and its installed assets as development instrumentation; review or remove them before distributing your game.

## Use the CLI without an AI client

Run these from your game's project folder:

```bash
gms --help
gms --project-root . texture-groups list
gms --json --project-root . texture-groups list   # Stable JSON output (schema v1.0)
gms maintenance normalize-names
```

The normalization command previews naming changes. Add `--fix` only when you intend to apply them. To create an asset or compile:

```bash
gms --project-root . asset create script my_function
gms --project-root . run compile
```

The script goes into its default folder. To pick a folder, add `--parent-path` with one that already exists in your game, such as `--parent-path "folders/Scripts.yy"`. Asset creation writes project files, and compilation requires the GameMaker toolchain. See the [CLI documentation](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/cli/docs/README.md) and `gms <command> --help` for available arguments.

## Safety and privacy

- **Choose the project deliberately.** Each MCP server process pins one GameMaker project at startup and checks project-relative access against that boundary. Use separate server entries for separate projects. Sprite PNG inputs must be inside the pinned project.
- **Project context goes to your client.** Tools intentionally return source and asset metadata from the selected game. Only connect a project whose contents you are willing to share with that AI client/provider. A local server does not make a cloud AI conversation private.
- **Use version control or backups.** Guarded operations, validation, and rollback mechanisms reduce risk; they do not guarantee that every AI edit is correct or recoverable. Avoid editing the same files simultaneously in the GameMaker IDE and through an assistant.
- **Usage telemetry is off by default.** Interactive CLI setup can ask for consent; MCP startup never prompts on stdio. Default usage events exclude paths, command arguments, output, project names, usernames, emails, hostnames, and persistent IDs. Check or disable it with `gms telemetry status` or `gms telemetry disable`.
  Events include a random per-process session ID; a persistent install hash is separately opt-in. The receiver sees transport network metadata. Local pending events are limited to seven days, 1,000 events, and 1 MiB; disabling clears them and prevents subsequent uploads. The service keeps raw events with their IDs for 90 days and identifier-free aggregates for 24 calendar months. We store daily totals and usage events long term. Each weekly archive drops install hashes, replaces session and event IDs with fresh random IDs, and measures time from the first observed event in each session. This preserves activity within a session without a persistent installation ID. Unusual activity may still be recognizable. See [release and telemetry operations](documentation/RELEASING.md).
- **Local does not mean offline.** Documentation lookup and update checks can access online services. Update checks are cached for a day, retried after an hour when they fail, and disabled entirely with `GMS_MCP_DISABLE_UPDATE_CHECK=1`. SDK OpenTelemetry spans require a host-configured exporter; GMS MCP does not configure an external tracing service itself.
- **Keep diagnostics private.** Automatic MCP diagnostic logs live outside the game under `~/.gms-mcp/logs/<opaque-project-id>/`. Review logs and screenshots before sharing them; never attach credentials or proprietary game files to a public issue.

The generated client configurations use **stdio**, with the client starting a local server process. An optional bearer-authenticated **Streamable HTTP** transport is restricted to loopback, checks Host/Origin headers, and limits request bodies to 1 MiB. It is not a public or shared remote-server deployment mode. Follow the [HTTP configuration guide](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/CONFIGURATION.md#local-streamable-http); keep its token out of committed configuration and logs.

## Compatibility and limits

**GameMaker:** build/run defaults follow the host platform: Windows, macOS, or Linux. VM and YYC compilation depend on installed toolchains; isolated macOS runs currently support VM only and reject YYC before launch. GMRT labels are currently rejected because the required Igor command-line contract is not implemented. Runtime selection and pinning are available through `gm_runtime_list`, `gm_runtime_pin`, `gm_runtime_unpin`, and `gm_runtime_verify` in the `runtime` toolset.

**AI clients:** installer support means configuration generation and repository tests, not certification of every client release. Optional dashboard rendering, resource subscriptions, and Resolve choices depend on negotiated client capabilities. The dashboard also returns text and structured data without MCP Apps support.

**MCP:** the package pins Python SDK `mcp` and `mcp-types` to `2.4.1`. Compatibility tests cover protocol `2026-07-28` and legacy `2025-11-25`, including real stdio and authenticated local HTTP calls, header-routed project selection, and omitted legacy request metadata. SDK/package version numbers are distinct from protocol revision dates. Modern-mode features include cache hints, live resource updates after mutations or external edits, URI templates, and multi-round Resolve choices for exceptional mutations. See the [runtime capability contract](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/CLIENT_SUPPORT_MATRIX.md#runtime-capability-contract).

<details>
<summary>Optional official ResourceTool validation</summary>

This integration checks compatibility with YoYo's ResourceTool through an installed official `gm-cli`. It is disabled by default, is not an official affiliation, and is **not a mutation backend**.

Configure the server environment with the opt-in `resourcetool` toolset, an absolute executable path, its independently verified SHA-256, and the fixed argument contract:

```text
GMS_MCP_TOOLSETS=resourcetool
GMS_MCP_RESOURCETOOL_ENABLED=1
GMS_MCP_RESOURCETOOL_EXECUTABLE=<absolute path to the trusted gm-cli executable>
GMS_MCP_RESOURCETOOL_SHA256=<verified SHA-256 of that executable>
GMS_MCP_RESOURCETOOL_ARGUMENTS_JSON=["resourcetool","eval","resource list","{project_copy_yyp}"]
```

These are configuration values, not a shell script. Do not enable them in the read-only `safe` profile.

`gm_resourcetool_validate` requires the configured `gm-cli` executable to match its pinned SHA-256, rejects symlinks and private-file/content conventions, and copies the complete project into a task-owned temporary directory. It runs the fixed `resource list` command in an OS sandbox that blocks network access, live-project reads, and host writes; platforms without the required sandbox fail closed. ResourceTool may normalize project metadata while loading even for this query, so the complete copy is checksummed before and after and any rewrite is reported as a failed validation. The run holds the project lock, so concurrent edits by other agents are neither copied mid-write nor blamed on ResourceTool, and `.gms_mcp` tool state is excluded from the copy and checksums. Child output is suppressed, and cleanup happens before returning. A rewrite, timeout, nonzero exit, ambiguous `.yyp`, identity mismatch, private data, or altered command contract fails closed. This validates ResourceTool project-list compatibility; it is not a mutation backend.

</details>

## Troubleshooting

| Symptom | Check |
| --- | --- |
| The client cannot launch `gms-mcp` | Confirm the package is installed and its executables are on the client's PATH. Restart the client after installation. |
| The client reports the server closed its connection at startup | Upgrade first: current servers start even when the client passes `GM_PROJECT_ROOT` unexpanded (for example `${CLAUDE_PROJECT_DIR}/gamemaker` where the client does not define the variable) and report it in `gm_project_info`. Then run `gms-mcp doctor` from the workspace. The server refuses a project folder containing a link that leaves it (for example a virtual environment or `node_modules/.bin`) or a hard-linked file outside the root `.git`, `.hg` or `.svn` folder (the tools never write there, so a local `git clone` is fine); doctor names the entry. Point `GM_PROJECT_ROOT` at the folder that holds only the GameMaker project, or move the tooling out. |
| Config exists, but no tools appear | Complete the client's registration/import step, restart its MCP connection, and call `gm_capabilities`. Installer readiness is a config check, not proof of a live connection. |
| Editing or build tools are missing | Check the active profile. `safe` intentionally omits them; select `standard`/`full` and restart. |
| The wrong project is detected | Run setup from the game workspace and specify `--gm-project-root path/to/game` when needed. Restart the server after changing the target. |
| A build fails | Run `gms-mcp doctor --full`; check the selected runtime, licence/access credentials, target SDKs, and returned compiler diagnostics. |
| Several idle MCP connections use CPU | Upgrade `gms-mcp` and reconnect when current work has finished. Project scans run only while a client subscribes to project resource updates, stop after the last subscriber disconnects, and back off after expensive scans. |
| The bridge runs but has no game connection or logs | Check the startup-room instance, networking requirements, port conflicts, and use of `__mcp_log()`. Follow the bridge guide before recompiling repeatedly. |

### Codex setup and checks

Use the same explicit configuration path as the quick start:

```bash
gms-mcp-init --client codex --scope workspace --action check --config-path .codex/config.toml
gms-mcp-init --client codex --scope workspace --action check-json --config-path .codex/config.toml
gms-mcp-init --client codex --scope workspace --action setup --config-path .codex/config.toml --dry-run
```

Setup merges preserve unrelated servers and TOML tables. In an existing `gms` entry only installer-owned keys (`command`, `args`, `cwd` and the profile/project `env` keys) are replaced; other settings such as `GMS_MCP_GMS_PATH`, `startup_timeout_sec` and comments are kept, and removed installer keys are listed. New Codex entries also get `tool_timeout_sec = 3600`, since compiles and test runs outlast Codex's default tool limit; an existing value is kept. Each write holds a per-file installer lock, refuses to replace a file another program changed meanwhile, keeps the file's mode and owner, and first saves a private backup under `~/.gms-mcp/backups` (the newest five per file). Setup rejects symlink destinations, `..` components or workspace paths outside the repository, and skill and plugin installs refuse linked folders and files. Merging into an existing workspace entry also removes overrides that change what code runs or where data goes (such as `PYTHONPATH`, `GIT_*` settings or an `envFile`), and lists them; an explicit `GMS_MCP_TELEMETRY=off` is kept. `--server-name` accepts only letters, digits, `_` and `-`, and the merged TOML is parsed before it is written. The global target honours `CODEX_HOME` (default `~/.codex/config.toml`). Python module launchers use `-P` to prevent project files shadowing installed packages. Workspace configs omit host-specific `GMS_MCP_GMS_PATH` overrides. Checks redact secret-like values and run even when `gms-mcp` itself is not installed. Dry-run setup previews only the target server entry without writing, omitting unrelated config and replacing private paths. Workspace Codex configuration stores project roots relative to the repository and sets `cwd` to the workspace root they are resolved from; roots outside that workspace are rejected. Generated launchers use absolute paths (`gms-mcp` from `PATH` or beside the installer's Python, otherwise setup stops and suggests `pipx install gms-mcp` or `--mode python-module`; the installer's own Python for `--mode python-module`, which is checked to import `gms_mcp` first; or `uvx` from `PATH` with `--refresh-package gms-mcp gms-mcp` for `--mode uvx`, trading startup/network overhead for automatic updates) because GUI clients may start servers without your shell `PATH`. `--dry-run` and `--codex-dry-run-only` parse existing configs, write nothing, start no other program, queue no telemetry and never prompt. Global configuration deliberately leaves project resolution to the server's startup workspace. The older `--codex-check`, `--codex-check-json`, and `--codex-dry-run-only` helpers target the initializer's default snippet/global paths, not the custom project config above.

### Updates

```bash
gms upgrade
gms-mcp doctor
```

`gms upgrade` (or `gms-mcp upgrade`) detects whether the active install came from `uv tool`, `pipx`, or `pip` and upgrades that exact environment (pass `--check` or `--dry-run` to preview). Restart your MCP connection after upgrading.

If you prefer automatic freshness on client launch (trading cold-start/network overhead and version pinning), configure clients with `--mode uvx`:

```bash
gms-mcp-init --client codex --scope workspace --action app-setup --config-path .codex/config.toml --mode uvx
```

Cached PyPI/GitHub checks (24h TTL) also surface once-daily notices on `gms` stderr and once-per-session (plus on tool errors) `update_available` hints in MCP tool responses, alongside `gm_check_updates` and `gms://system/updates`. Set `GMS_MCP_DISABLE_UPDATE_CHECK=1` to disable update checks and notices.

## Documentation

| Guide | Contents |
| --- | --- |
| [Configuration](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/CONFIGURATION.md) | Naming rules, project configuration, server transports, and runtime settings. |
| [Client support](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/CLIENT_SUPPORT_MATRIX.md) | Setup actions, scopes, and optional MCP capability behaviour. |
| [Compatibility matrix](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/COMPATIBILITY_MATRIX.md) | Generated installer/profile declarations and their test-evidence boundary. |
| [Live-game bridge](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/documentation/BRIDGE.md) | Installation, instrumentation, command workflow, and troubleshooting. |
| [Codex MCP configuration](https://developers.openai.com/codex/mcp/) | Official client configuration, project trust, and connection controls. |
| [CLI reference](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/cli/docs/README.md) | Direct command-line workflows. |
| [Changelog](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/CHANGELOG.md) | Project change history. |

The repository also includes a Claude plugin with workflow skills and hooks. The `gms skills install` command supports skill installation, including `gms skills install --openclaw --project` for workspace-scoped OpenClaw skills. Skills are instructions for the assistant, not additional server permissions.

## Development and verification

Contribute against `dev`; maintainers promote `dev` → `pre-release` → `main`. See [Contributing](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/CONTRIBUTING.md).

From a source checkout, using [uv](https://docs.astral.sh/uv/):

```bash
uv sync --frozen --all-extras --python 3.12
uv run --frozen pytest -q
uv run --frozen pytest cli/tests/python/test_final_verification.py
uv run --frozen python scripts/generate_quality_reports.py
```

CI runs core tests on Linux and Windows across Python 3.11–3.13, plus macOS runner/session tests across Python 3.11–3.13. It also checks MCP protocol behaviour, locked dependencies for known vulnerabilities, package privacy boundaries, and tool-registration parity. These checks are evidence of tested behaviour, not a guarantee that a project or dependency is free of defects.

Release publication requires passing **real GameMaker 2024 and 2026 LTS certification** from the exact push-triggered CI run on disposable Linux, Windows, and macOS runners. A generated MCP fixture alone does not establish compile/run compatibility. Build archives must also pass the public-file allowlist; local reports, service operations, development tests, and CI configuration are excluded from published packages.

<details>
<summary>Maintainer smoke tests and release gates</summary>

Run the full Python runner, final verification tests, and quality reports before promotion:

```bash
uv run --frozen python cli/tests/python/run_all_tests.py
uv run --frozen pytest cli/tests/python/test_final_verification.py
GMS_MCP_TOOLSETS=all uv run --frozen python scripts/run_mcp_tool_smoke.py \
  --init-minimal-base \
  --base-project build/mcp-smoke/base-project \
  --work-root build/mcp-smoke/work \
  --output build/reports/mcp_tool_smoke_report.json
uv run --frozen python scripts/generate_quality_reports.py
```

The report generator enforces 85% overall coverage, 50% per-module coverage, and runtime/source tool-registration parity. Executed MCP smoke calls are reported separately from static test-source references. Quality artifacts include the coverage/JUnit reports, `TEST_COVERAGE_REPORT.md`, `MCP_TOOL_VALIDATION_REPORT.md`, `mcp_tool_smoke_report.json`, and `quality_summary.json`.

On a configured GameMaker machine, run both version-authored fixtures:

```bash
uv run --frozen python scripts/run_real_gamemaker_smoke.py \
  --fixture-name gm-2024 \
  --expected-runtime-version 2024.14.4.268 \
  --required

uv run --frozen python scripts/run_real_gamemaker_smoke.py \
  --fixture-name gm-2026-lts \
  --expected-runtime-version 2026.1.1.30 \
  --required
```

Publication is chained to successful push-triggered CI on `dev`, `pre-release`, or `main`; skipped or missing real-GameMaker certification blocks PyPI publication. Keep `GAMEMAKER_ACCESS_KEY` in the branch-restricted `gamemaker-ci` environment, never in source or repository-wide configuration. A manually dispatched CI run with `run_real_gamemaker_smoke` can validate the licensed matrix but cannot trigger publication. Confirm release-bound CI passes on `main` after promotion.

</details>

## Support and licence

Report reproducible bugs or request features through [GitHub Issues](https://github.com/Ampersand-Game-Studios/gms-mcp/issues). Include the GMS MCP version, OS, client, GameMaker runtime if relevant, and sanitized reproduction steps. Use a minimal non-proprietary project rather than uploading your working game. Do not post secrets or exploitable security details publicly; follow [SECURITY.md](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/SECURITY.md) and use [GitHub Private Vulnerability Reporting](https://github.com/Ampersand-Game-Studios/gms-mcp/security/advisories/new).

GMS MCP is released under the [MIT licence](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/LICENSE); see [NOTICE](https://github.com/Ampersand-Game-Studios/gms-mcp/blob/main/NOTICE) for third-party trademarks and dependency attributions. GameMaker and your AI client's own terms and licensing still apply. If the tools help you build your game, a [GitHub star](https://github.com/Ampersand-Game-Studios/gms-mcp) helps other developers find the project.
