# Content Review Path

This document records where every user-facing and agent-facing text surface in GMS MCP is edited, how changes reach users, and who signs off on changes.

## Ownership and sign-off

- **Primary owner and approver:** `@callumlory` (Ampersand Game Studios), enforced via [`.github/CODEOWNERS`](../.github/CODEOWNERS).
- **Branch policy:** All changes land through pull requests against `dev` in `gms-mcp`, then promote `dev` -> `pre-release` -> `main`. Changes to `gms-mcp-menu` land via pull requests against `main`.
- **Style standards:** Reviewers check user-facing and agent-facing copy against [VOICE_GUIDE.md](VOICE_GUIDE.md), [TERM_LIST.md](TERM_LIST.md), and [`NOTICE`](../NOTICE).

## Where each surface is edited

| Surface | Edited at | Published via | Approver |
| --- | --- | --- | --- |
| Repository README and PyPI long description | `gms-mcp/README.md` | GitHub `main` and PyPI release build | `@callumlory` |
| Package metadata (summary, classifiers, URLs) | `gms-mcp/pyproject.toml` | PyPI release build | `@callumlory` |
| Changelog | `gms-mcp/CHANGELOG.md` | GitHub `main` | `@callumlory` |
| Technical guides, voice guide, term list, release contract | `gms-mcp/documentation/*.md` | GitHub `main` | `@callumlory` |
| Security policy | `gms-mcp/SECURITY.md` | GitHub Security tab and `main` | `@callumlory` |
| Third-party rights and trademark notice | `gms-mcp/NOTICE` | GitHub `main` | `@callumlory` |
| CLI reference docs | `gms-mcp/cli/docs/*.md` | GitHub `main` | `@callumlory` |
| `gms` CLI help, errors, and JSON messages | `gms-mcp/src/gms_helpers/` | PyPI release build | `@callumlory` |
| `gms-mcp` / `gms-mcp-init` CLI help, prompts, and diagnostics | `gms-mcp/src/gms_mcp/` | PyPI release build | `@callumlory` |
| MCP tool descriptions, resources, and workflow prompts | `gms-mcp/src/gms_mcp/server/` | PyPI release build | `@callumlory` |
| Project dashboard HTML/CSS/status copy | `gms-mcp/src/gms_mcp/server/mcp_apps.py` | PyPI release build | `@callumlory` |
| Bundled Claude plugin, skills, and hook messages | `gms-mcp/skills/gms-mcp/`, `gms-mcp/hooks/`, `gms-mcp/.claude-plugin/` | PyPI release build and Claude plugin install | `@callumlory` |
| Telemetry worker error messages and archive docs | `gms-mcp/services/telemetry/`, `gms-mcp/services/telemetry-archive/README.md` | Wrangler deploy and GitHub `main` | `@callumlory` |
| Issue and PR templates | `gms-mcp/.github/ISSUE_TEMPLATE/`, `gms-mcp/.github/PULL_REQUEST_TEMPLATE.md` | GitHub `main` | `@callumlory` |
| Maintainer menu bar app UI and docs | `gms-mcp-menu/Sources/`, `gms-mcp-menu/README.md`, `gms-mcp-menu/docs/` | `gms-mcp-menu` release tags and `main` | `@callumlory` |
