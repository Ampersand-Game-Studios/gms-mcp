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

### 2026-12-17 · commit 1981be6 · Rating 3.3/5

- Prior: 3.0/5 on 2026-12-17
- Brief average 3.34/5 across 43 controls
- Open: 0 broken, 2 missing (0 high severity)
- Against 8771653: 12 rows moved, 0 added, 0 removed
  - AI-02: Prevention 2→4, Exposure 3→4, Data care 4→-, Detection 2→3. PR #193 (3980a3a, 6a7427e) drops the HTTP bearer token from child environments and makes dry-run mandatory for gm_game_command and gm_game_stop
  - AI-03: Prevention 2→3, Blast radius -→4, Exposure 3→4, Patching -→3, Detection 2→3. PR #193 (3980a3a, 6a7427e) caps background runs at 8 active and 16 kept
  - AI-05: Prevention 2→4, Blast radius 3→4, Exposure 3→4. PR #193 (3980a3a, 6a7427e) makes the forced safe-delete preview list every detached reference and deleted code file
  - AI-07: Prevention 2→4, Blast radius 3→4, Exposure 3→4, Data care 3→-, Detection 3→2. PR #193 (3980a3a, 6a7427e) stops runs only by their own process group and puts background Igor in its own group
  - API-01: Data care 3→4, Response 4→3. PR #193 (3980a3a, 6a7427e) removes the bearer token from the process environment at start
  - DESK-01: Prevention 3→4, Data care 4→-. PR #193 (3980a3a, 6a7427e) bounds release metadata reads and limits manual fetches and redirects to the manual host
  - DESK-02: Prevention 3→4, Exposure 3→4, Data care 3→4. PR #193 (3980a3a, 6a7427e) git-ignores .gms_mcp, refuses links there and redacts host paths in saved results
  - DESK-04: Prevention 2→4, Blast radius 2→3, Exposure 3→4, Data care 3→4, Detection 2→3. PR #193 (3980a3a, 6a7427e) refuses links and .. in config paths, writes atomically and drops unsafe env overrides
  - DESK-05: Prevention 2→4, Exposure 3→4, Detection 2→3. PR #193 (3980a3a, 6a7427e) refuses to write skills and plugins through links and resolves OpenClaw from trusted paths without running it in previews
  - DESK-06: Prevention 2→4, Exposure 3→4, Data care 3→4, Detection 2→3. PR #193 (3980a3a, 6a7427e) skips discovery candidates that link outside the workspace
  - DESK-08: Prevention 2→4, Exposure 3→4, Data care 3→4, Detection 2→3. PR #193 (3980a3a, 6a7427e) fixes the telemetry endpoint, honours the opt-out on enable and flush, and respects read-only in bootstrap
  - SHARE-05: Prevention 3→4, Blast radius 4→3, Exposure 3→4, Data care 2→3, Detection 2→3. PR #193 (3980a3a, 6a7427e) redacts camelCase credential keys and host paths in saved results
- The downward moves (AI-07 Detection, API-01 Response, SHARE-05 Blast radius) and the measures now left blank are the fresh scorer's reading of the same evidence, not effects of PR #193.
- AI-06 awaits re-score: PR #193 also git-ignores the `.gms_mcp/` folder its snapshots live in.

### 2026-12-17 · delta review of dev after PRs #191 and #192 · Rating 3.3/5 (unchanged)

- Read the new `services/telemetry-archive` job and the switch of `publish.yml` from `workflow_run` to `push` (same `pypi` environment, `id-token: write` only on the publish job, actions still pinned by SHA, the push CI run for the same commit still required).
- Two hardening faults in the archive job, reproduced with a local HTTP server and fixed in PR #193: it followed redirects with its bearer token attached, and it wrote manifest object keys such as `../x` outside its temporary folder. Both need a hostile or misrouted archive service, so no row moved; they belong to DATA-02 and SHARE-05.
- Repository settings still off: Dependabot alerts, code scanning (no analysis), secret scanning for non-provider patterns and validity checks. Secret scanning and push protection are on; no open secret alerts.

### 2026-12-17 · daily review of main 1db93aa and dev 4182f4b · Rating 3.3/5 (unchanged)

- Changes since the last round (`services/telemetry-archive/run.sh` unbuffered output, the Python 3.11 progress-reporter fix in `progress.py`) touch no control.
- API-06 reproduced against a live loopback server: wrong or missing tokens (`401`) and oversized bodies (`413`) left no trace; the SDK already logged `421` Host and `403` Origin refusals. Fixed: every refusal now writes one throttled stderr line without the token or request. API-06 awaits re-score by a fresh scorer, as does AI-06.
- Secrets: no hit in the checkout beyond the known placeholders; one tracked image and one past image version over 512 KB not scanned. Dependency audits (pip-audit runtime, dev and build; npm audit) found nothing.
- Repository settings still off: Dependabot alerts, code scanning (no analysis), private vulnerability reporting, secret scanning for non-provider patterns and validity checks.

### 2026-12-18 · commit 0512a0b · Rating 3.4/5

- Prior: 3.3/5 on 2026-12-17
- Brief average 3.41/5 across 43 controls
- Open: 0 broken, 1 missing (0 high severity)
- Against HEAD: 1 rows moved, 0 added, 0 removed
  - API-06: Detection 0→3, Response -→3. PR #200 (ab6e005) logs every refused request
- Read every change since the last round on dev 0512a0b: the upgrade command, update notices, uvx launcher, compile baselines, path spellings, folder deletion, stop markers, telemetry families and the telemetry archive migration.
- One confirmed fault, reproduced with a planted `pip.py`: `gms upgrade` on a pip install ran Python with the current folder on the import path. Fixed with `-P` and a regression test before it reached a stable release (DESK-01).
- Scored in the maintenance session that made the fix, not by a separate fresh scorer. AI-06 still awaits re-score.
- SHARE-06: GitHub private vulnerability reporting is now on; `SECURITY.md` is in open PR #205, so the row stays Missing until that merges.
- Secrets: the 10 checkout hits are names and fixtures, and the 2 history-only hits are a constant's key name and a log reason label; one image over 512 KB and one past version of it not scanned. Dependency audits (pip-audit runtime, dev and build; npm audit) found nothing.
- Repository settings still off: Dependabot alerts, code scanning (no analysis), secret scanning for non-provider patterns and validity checks.

### 2026-12-19 · commit 809d3b7 · Rating 3.5/5

- Prior: 3.4/5 on 2026-12-18
- Brief average 3.50/5 across 43 controls
- Open: 0 broken, 0 missing (0 high severity)
- Against HEAD: 2 rows moved, 0 added, 0 removed
  - API2-06: Detection -→3. PR #205 (06c6ec4) adds 100%-sampled structured JSON security/admin logs, optional SECURITY_ALERT_WEBHOOK_URL delivery, and services/telemetry/notifications.json
  - SHARE-06: Detection 0→4, Response 0→4. PR #205 (06c6ec4) adds SECURITY.md and Security Incident Response Runbook in documentation/RELEASING.md; GitHub private vulnerability reporting enabled (live-verified 2026-12-19)
- Reviewed `#205` (security policy, telemetry structured logging/staging, `mcp_apps.py`, CLI `-P` wrappers) and `#213` (verified-tree promotion fast-path `verify_promoted_tree.py`, `promote_release.py`, `ci.yml`, `publish.yml`) alongside a full-codebase sweep.
- Two confirmed issues reproduced and fixed in this batch (marked `Needs rescore` for a separate fresh scorer, alongside `AI-06`):
  - `AI-02`: `gm_build_stop` and `gm_live_reload_stop` were not in `_DESTRUCTIVE_STATE_OPERATIONS`, so `GMS_MCP_REQUIRE_DRY_RUN=1` allowed them while blocking `gm_run_stop` and `gm_game_stop`. Added both with regression tests.
  - `API2-01` / `API2-04`: `services/telemetry/src/index.js` compared `TELEMETRY_ARCHIVE_TOKEN` and `TELEMETRY_RETENTION_TOKEN` with plain string equality, accepted plain HTTP on production hosts without redirect/refusal, omitted HSTS/CSP/Referrer-Policy/Permissions-Policy/X-Frame-Options headers, and followed redirects on security alert webhooks. Hardened and deployed to staging (`d97a406c`) and production (`b75d815d`, `ingest-security-v11`); live probes for both `Headers` and `HTTP redirect` now pass.
- Secrets: 11 checkout hits are non-secret names/fixtures (`invalid_token`, `local-test-token`, `TextureGroups`, etc.); 1 history-only hit is the previously reviewed key name; `documentation/assets/gms-mcp-icon.png` (>512 KB) and its 1 past version were not scanned. `pip-audit --strict` (upgraded `uv.lock`) and `npm audit --audit-level=low` (`services/telemetry`) are clean.
- Repository settings still off: Dependabot alerts (`vulnerability-alerts` 404), code scanning (`code-scanning/alerts` 404), secret scanning non-provider patterns, and secret scanning validity checks. Private vulnerability reporting, secret scanning, push protection, and Dependabot security updates are on; 0 open secret scanning alerts.

### 2026-12-26 · daily review of main d4c468e and dev 2334dec · Rating 3.5/5 (unchanged)

- Reviewed `#219` (registry timeouts and lazy toolset startup), `#222` (`scripts/audit_dependencies.py` accepting unfixed `GHSA-rr9w-vmjp-9cg9` / `CVE-2026-137940` in `pillow==13.0.0` only while `ImageMath` is unused and no upstream fix exists), `#223` (test suite cleanup), and `#220` (`DirectReader` worker reuse and cached directory listings in `path_safety.py`).
- Confirmed and reproduced one symlink-boundary fault introduced in `#220` (`DESK-02` / `AI-05` scope, before reaching `main`): `project_files(..., below=...)` and `_current_directories` followed symlinked `below` directories outside the project (both uncached and after cache priming), uncached `project_files` returned escaping file symlinks, and cached `_listed_project_files` / `project_tree_entries` did not re-check `_resolves_inside` on retargeted chained symlinks. Fixed in `src/gms_helpers/path_safety.py` with regression tests in `cli/tests/python/test_project_scan_reuse.py` before reaching `main` (rating unchanged at `3.5/5`).
- Secrets: 0 secret-shaped strings; 11 checkout hits and 1 history-only hit are the previously reviewed benign names/fixtures; `documentation/assets/gms-mcp-icon.png` (>512 KB) and its 1 past version were not scanned.
- Dependency audits: `scripts/audit_dependencies.py` passes on the upgraded `uv.lock` (only `pillow==13.0.0` `GHSA-rr9w-vmjp-9cg9` accepted; `ImageMath` absent from `src/` and PNG-only decoding verified in `sprite_import.py`); `npm audit --audit-level=low` in `services/telemetry` reports 0 vulnerabilities.
- Live probes on production telemetry (`Headers` HTTP 200, `missing: none`; `HTTP redirect`; `Exposed files`) and 0 open secret scanning alerts all pass. Repository settings still off: Dependabot alerts (`404`), code scanning (`404`), secret scanning non-provider patterns, and secret scanning validity checks.

### 2026-12-30 · daily review of main bee0a14 and dev 80cc782 · Rating 3.5/5 (unchanged)

- Reviewed all code changes on `origin/main` since `9495033` (`#224` `path_safety.py`, `kept_worker.py`, `transactions.py`, `direct.py`, `gamemaker_mcp_server.py`, `project.py`, `PlainPaths`, `FileMemory`, `OneLookMiddleware`; `#230`/`#238` release floor; `#231`/`#232`/`#241` public and output contracts) plus `#242`, `#247`, and `#248`. Verified `kept_worker.py` environment isolation (`child_environment()`, `_environment_of`), fd redirection, `_TAKEN` replay guard, `_project_read_lock_path` symlink containment, `look_again()` invalidation on writes/subprocesses/locks, and `PlainPaths`/`_listed_project_files` fallback whenever links or non-plain paths exist. No confirmed code defects found.
- Upgraded `anyio` (`4.16.0 → 4.17.0`) and added the `anyio>=4.17.0,<5` runtime floor in `pyproject.toml` so PyPI installs receive upstream security fixes (`GHSA-rj4j-hmqp-rh3q` local UNIX socket `local_mode` symlink race and `#1501` path-like `command` shell execution in `run_process()`/`open_process()`).
- Secrets: 0 secret-shaped strings; 11 checkout hits and 1 history-only hit are the previously reviewed benign names/fixtures; `documentation/assets/gms-mcp-icon.png` (>512 KB) and its 1 past version were not scanned.
- Dependency audits: `scripts/audit_dependencies.py` passes on the upgraded `uv.lock` (only `pillow==13.0.0` `GHSA-rr9w-vmjp-9cg9` accepted; `ImageMath` absent from `src/` and PNG-only decoding verified); `npm audit --audit-level=low` in `services/telemetry` reports 0 vulnerabilities; all 6 pinned GitHub Actions SHAs are current.
- Live probes on production telemetry (`Headers` HTTP 200, `missing: none`; `HTTP redirect`; `Exposed files`) and 0 open secret scanning alerts all pass. Repository settings still off: Dependabot alerts (`404`), code scanning (`404`), secret scanning non-provider patterns, and secret scanning validity checks.
