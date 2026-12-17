# GMS MCP security map

The security map scores each control on each attack surface of GMS MCP: the agent tool surface, the local server and CLI (installer, hooks, game bridge, update checks, telemetry client), the optional loopback HTTP transport, the Cloudflare telemetry service, its R2 storage and the Cloudflare account, and the shared repository and CI controls. `security-map.csv` is the record; `security-map.html` is a view of it. The brief is `security-map.brief.json` (provisional until the owner confirms it).

## Brief in words

Judge whether a prompt-injected agent, a hostile project checkout, another local process or web page, a network attacker on update checks, an internet sender to the telemetry endpoint, or a compromised dependency or workflow can make GMS MCP read, write, run or leak anything outside what the user asked for. The measures are Prevention, Blast radius, Exposure, Data care, Patching, Detection and Response (Secrets and Abuse rows use their own subsets).

## What was checked

- Code: four independent reviewers covered MCP transports and tools, filesystem and destructive operations, processes, the bridge and network clients, and the installer, hooks, telemetry, packaging and CI; every confirmed finding was reproduced with a focused script or real-process check.
- Secrets: the secret scan read every tracked file and every commit of every ref; one icon over 512 KB (and its one past version) was not scanned.
- Live, read-only: GitHub security settings, alerts, branch protection, environments and Actions permissions; the telemetry `/health` endpoint, its headers and plain-HTTP behaviour; with the maintainer's Cloudflare login, the R2 bucket's public access and domains and the Worker's deployment history.
- Audits: `pip-audit --strict` on the full uv lock and `npm audit` on the Worker lock.

## Not checked

- MFA and recovery settings on the GitHub and Cloudflare owner accounts (not readable with the available scopes).
- Dependabot and code-scanning alert lists: Dependabot alerts are disabled and code scanning has no analysis, so there is nothing to read; this is reported as a setting that is off, not a clean result.
- Account-level Cloudflare notifications.

## Re-running

```bash
SKILLS="$HOME/.claude/skills"; SECMAP="$SKILLS/security-map"
secmap() { python3 "$SKILLS/ux-map/scripts/ux_map.py" --rubric "$SECMAP/rubric.json" "$@"; }
sechelp() { python3 "$SECMAP/scripts/security_map.py" "$@"; }
sechelp secrets --root . --brief docs/design/security-map.brief.json --out "$WORK/secrets.json"
sechelp live --root . --brief docs/design/security-map.brief.json --out "$WORK/live.json"
secmap summary --csv docs/design/security-map.csv
sechelp rating --csv docs/design/security-map.csv --against <last scored commit> --record docs/design/security-map.md
```

The page is `docs/design/security-map.html`, built with `secmap view`.

## History

### 2026-12-17 · baseline, code at 16a4f66 (origin/main before PR #193) · Rating 3.0/5

- Prior: none: this round sets the baseline
- Brief average 3.19/5 across 43 controls (capped at 3 by 2 open high-severity gaps)
- Open: 8 broken, 2 missing (2 high severity)
