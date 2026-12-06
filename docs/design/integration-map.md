# GMS MCP integration map

## Scope and state reviewed
- Repository: `gms-mcp` on branch `dev` at commit `1147821` (reviewed with working-tree edits as they stood on 2026-12-06; no product code modified).
- Scorer: `gemini-4-neon` (fresh independent subagents on packed slices; default judgment scorer `claude-opus-5-5` was rate-limited on Claude API).
- Read-only scenario and live checks: `python3 docs/design/integration_checks.py <check>`, recorded in `integration-map.live.json` (3 passed, 2 failed).

## Key findings
- **GMS Fire seam (2.6/5):** `documentation/CONFIGURATION.md` and `src/gms_helpers/live_reload.py` put `--project` before the `fire` subcommand across all four commands, which GMS Fire's subparsers reject immediately. The example config also names `fire` instead of the installed `gms-fire` script and cites a nonexistent `.gms-fire/status.json`. Beyond setup, `live_reload.py` wraps only `start`/`stop`/`status` (no `sync`, `eval`, `restart` or `events`), does not share `~/.gms-mcp/locks` build slots or running-game leases with Fire, and drops Fire's stdout JSON error when stderr is empty.
- **Claude plugin hooks (CLI-08, CLI-02, CLI-04):** `hooks/hooks.json` matches only legacy `gm_run` and `gm_compile`, silently skipping `gm_snapshot_compile`, `gm_test_run`, `gm_game_start` and `gm_live_reload_start`, and `.claude-plugin/plugin.json` carries no version or compatibility range.
- **Strong foundations:** `__mcp_bridge` previewed install/uninstall with SHA-256 tamper protection, cooperative `mkdir` locks in `~/.gms-mcp/locks`, multi-client config generation (Cursor, Codex, Claude Code, VS Code, Antigravity) and MCP 2026-07-28 capability negotiation are all solid.

## History

### 2026-12-06 · commit 1147821 · Rating 3.0/5

- Prior: none: this round sets the baseline
- Brief average 3.34/5 across 32 needs (capped at 3 by 4 open high-priority gaps)
- Open: 4 broken, 0 missing (4 high priority)
