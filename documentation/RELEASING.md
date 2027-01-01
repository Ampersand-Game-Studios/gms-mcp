# Release and operation contract

Work on `dev`, then promote `dev` → `pre-release` → `main`. A successful push-triggered CI run on these branches can publish to PyPI automatically. Manual CI dispatch does not publish. Do not push merely to test unless publication is authorized.

Versions come from `scripts/ci_version.py`: the next version is one patch above the latest final on PyPI, or `[tool.gms-mcp] release-floor` in `pyproject.toml` when that is higher (`dev` publishes `<next>.devN`, `pre-release` `<next>rcN`, `main` `<next>`). To start a new minor or major line, raise `release-floor` on `dev` and promote as usual. PyPI never accepts a version number that was published and deleted, so 0.1.0.post1 and 0.1.1 to at least 0.1.80, all from the project's old history, can never be used.

## Public contract

`contracts/public-surface.json` records every MCP tool (toolset, safety hints, and each argument a call is validated against, hidden ones included) and every `gms` command and option. Regenerate it after changing either with `uv run --frozen python3 scripts/public_contract.py`; CI fails when it is stale. CI also compares it with `main`, the last release, and fails on a breaking change: a tool, argument, command or option removed, an argument newly required, a type or accepted value narrowed, a tool moved to another toolset, or a tool no longer read-only or now destructive. Additions never break. To make a break on purpose, list its exact line from `--compare origin/main` in `contracts/accepted-breaks.json` with a reason, and note it in `CHANGELOG.md`.

`contracts/tool-outputs.json` records what each tool returns: one JSON Schema per tool for a successful result, and one shared schema for a failure (`ok: false` with an `error_code`; `error` is a string or an object with a `message`). Every tool promises `ok`; a field in `required` is always returned and may be relied on, and every listed field keeps its types. The test suite checks every tool result it produces against it and fails the test that broke it, and CI checks the MCP smoke results the same way. `--compare` also fails when a release returns less than `main` promised: a required field no longer always returned, or a field that may now hold another type or value. Returning more never breaks. The file is maintained by hand; for a new tool, record results and draft an entry with `GMS_MCP_RECORD_TOOL_RESULTS=build/tool-results uv run --frozen python3 -m pytest cli/tests/python -n auto` and `uv run --frozen python3 scripts/output_contract.py --draft build/tool-results` (it adds drafts only for tools without one), then review it against the tool's code: a draft from a single result promises only `ok`, so add every field the code always returns. A test that replaces a tool's handler with a stub is marked `@pytest.mark.stubbed_tool_results`, so its stub's results are not checked. Host-only fields (`command`, `pid` and the rest of `HOST_ONLY_RESULT_KEYS` in `src/gms_mcp/server/results.py`) are left out of results unless host diagnostics are on, as they are in tests, so a contract never requires one.

Each tool lists a cut-down copy of its contract as its `outputSchema`: under `result`, either its required fields with their types (`type`, `const`, `enum`) or the failure's. Leaving keywords out only widens a schema, so a result that keeps the contract keeps the listed schema too, which matters because clients such as Claude Code reject a result that does not. `scripts/public_contract.py` regenerates it into `src/gms_mcp/server/tool_output_schemas.py` (do not edit that file) and `--check` fails when it is stale; the test suite and `output_contract.py --validate` check results against it as well.

## Required release evidence

Use `scripts/check_onboarding.py` with the installed wheel for routine client verification. It exercises the Codex, Cursor and Claude Code configurations over MCP, including preview, apply, reconnect, conflict handling, undo and redo. These checks need no client sign-in or API key. A signed-in Cursor session is optional and only used when explicitly requested. Report protocol results separately from native client results.

Install only the committed dependencies with `uv sync --frozen --all-extras`. Run:

```sh
uv run --frozen python3 scripts/generate_quality_reports.py
uv run --frozen python3 -m pytest cli/tests/python/test_final_verification.py
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pyright
```

`scripts/generate_quality_reports.py` runs the full pytest suite in parallel (`pytest -n auto`) with coverage, validates MCP tool registration parity, and enforces the coverage gates: 85% overall statements, 50% per module, and 75% measured branches. For a fast full-suite run without coverage, use `uv run --frozen python3 cli/tests/python/run_all_tests.py`. `cli/tests/python/test_final_verification.py` is excluded from default pytest collection so full-suite runs do not execute its child suites twice; run it explicitly as the standalone release gate, where missing, empty, all-skipped, or failed required child suites block it. Test-source mentions are not executed MCP evidence.

CI runs the full Python suite in parallel across Linux (Python 3.11, sharded Python 3.12 coverage with separate package/MCP smoke verification, and Python 3.13), sharded Windows (Python 3.11 and 3.13, plus Windows MCP tool smoke), and a single macOS runner covering the full Python 3.12 suite plus Python 3.11 and 3.13 runner, session, and process-safety suites. Licensed GameMaker certification runs on one disposable runner per host OS (`ubuntu-24.04`, `windows-2025`, `macos-15`) certifying both synthetic fixture families (`gm-2024` with runtime `2024.14.4.268`, `gm-2026-lts` with runtime `2026.1.1.30`). Each fixture also applies a function rename and replacement across two scripts and two events, compiles the result, then verifies exact undo while preserving an independent edit. Each fixture also previews and compiles a room transform, camera, sprite origin and automatic collision bounds as a batch and checks exact undo. Each report must pass every semantic check, match the exact clean release commit and Git tree SHA (`HEAD^{tree}`), and use identical fixture source hashes across hosts. Missing or skipped certification blocks publication. Licensing is isolated in the branch-restricted `gamemaker-ci` environment and cleaned up after each job.

When promoting an unmodified tree from `dev` -> `pre-release` -> `main` (for example with `uv run python3 scripts/promote_release.py`), `scripts/verify_promoted_tree.py` verifies via GitHub's Git Data API that `HEAD^{tree}` is byte-for-byte identical to an already-passing upstream push CI run and cryptographically re-verifies all six direct real-GameMaker certification reports against that exact tree. Any diff or missing upstream certification fails closed and executes the full CI and GameMaker smoke matrix.

```sh
uv run --frozen python3 scripts/verify_release_certification.py build/release-certification \
  --expected linux-gm-2024 linux-gm-2026-lts windows-gm-2024 windows-gm-2026-lts macos-gm-2024 macos-gm-2026-lts \
  --expected-revision "$(git rev-parse HEAD)"
uv run --frozen python3 scripts/build_release.py --output-dir dist
```

The build uses locked build-backend tooling without an unlocked isolated environment, normalizes archive metadata to the source commit timestamp, builds twice, and requires byte-identical artifacts. Both builds and downloaded publication artifacts pass the package privacy allowlist. Existing output files are never deleted or overwritten. PyPI upload uses the pinned Trusted Publishing action only; the obsolete manual first-upload scripts were removed.

## Telemetry operation

The maintained Worker source, lockfile, tests, and deployment configuration are in `services/telemetry`. This replaces the missing local operations source recovered from the deployed `gms-mcp-telemetry-ingest` Worker. Runtime bindings continue to use the existing queue, R2 bucket, domain, and daily schedule; secrets are not included in source or distributions.

Before deployment, run `npm ci`, `npm run check`, `npm test`, `npm audit`, `npx wrangler whoami`, and `npx wrangler deploy --env staging --dry-run` in `services/telemetry`. Deploy changes to the isolated **staging** Worker first (`npm run deploy:staging` -> `gms-mcp-telemetry-ingest-staging`, backed by R2 bucket `gms-mcp-telemetry-staging`, queues `gms-mcp-telemetry-events-staging` / `gms-mcp-telemetry-events-staging-dlq`, and `https://gms-mcp-telemetry-staging.ampersandgamestudios.com`), verify staging `/health` and deployment version, and only then promote to production (`npm run deploy`). Read back `/health`, deployment version, bindings, and schedules after each deploy. Preserve the archive credential unless rotation is authorized; for a rotation, update every archive consumer, verify authenticated export, and keep credentials outside the checkout.

The server validates closed metadata schemas, bounds both compressed and decompressed input, and revalidates queued events against the time they were received, so delayed deliveries already charged to the budget are not dropped. The schema lives in `services/telemetry/src/event-schema.json`; the Python client mirrors it (a parity test keeps them identical), and the client discards a batch the service rejects with a non-retryable 4xx so one bad event cannot block later uploads. Each consumer invocation writes one raw object per event day (`raw/YYYY/MM/DD/batch-<id>.ndjson.gz`, keyed by the delivered message IDs so redelivery rewrites the same object); aggregates de-duplicate by event ID, so client resends in a different batch are counted once. Raw events are retained for 90 UTC days and identifier-free aggregates for 24 calendar months. The archive job (`services/telemetry-archive`) keeps daily aggregates and pseudonymized events long term. Every bundle uses fresh random session and event IDs, drops install hashes and replaces event timestamps with milliseconds since the first observed session event in that bundle. See the [archive format](../services/telemetry-archive/README.md). The daily schedule runs aggregation and retention independently: either can fail without stopping the other, and failures are logged and fail the run. Aggregation only re-reads days with raw objects uploaded since that day's last rollup. Cleanup traverses all expired dates, including missed scheduled runs; malformed or unrelated object keys are not deleted. The archive manifest returns at most `limit` (default and maximum 10,000) objects per page plus a `next_cursor` to pass back as `cursor`.

Ingestion requires JSON and a Cloudflare connection address. Before parsing, native rate-limit bindings allow approximately 60 requests per IP per minute and 300 requests per Cloudflare location per minute. Client-supplied forwarding headers and session/install IDs do not control these limits. The batch envelope rejects unknown keys, malformed send times, and duplicate IDs; event types must match their surface, and diagnostic categories and version formats are checked. IP addresses are used only by Cloudflare's rate limiter and never enter the telemetry queue or stored event data.

The single `IngestBudget` Durable Object applies atomic global limits of 300 accepted batches per UTC minute and 50,000 accepted events per UTC day. Its fixed counter record persists across Worker deployments and stores no request metadata. Each client network (IPv4 /24 or IPv6 /48) also has a 5,000-event daily share, checked first, in its own object named by a digest that changes every UTC day; that object holds only a counter and erases itself at the end of the day. Quota is reserved before queue submission, including failed submissions, to bound downstream growth conservatively. A protection outage returns 503 without enqueueing; exhausted quotas return 429 with `Retry-After`. Existing clients retain their bounded spool after upload failure. These limits bound ingestion, not total Cloudflare billing, and a public client cannot prove that an event describes genuine usage.

Retention is evaluated by UTC object-date prefixes: the cutoff day itself and all earlier dates expire. Raw retention keeps the last 90 UTC dates including the current day; aggregate cutoff calculation uses calendar months, not a 31-day approximation. The preview reports those exact cutoff dates before deletion.

Telemetry is optional, best-effort analytics, not a durable business-event store. The queue retains pending deliveries for 24 hours and retries failed consumption three times, then moves the messages to the `gms-mcp-telemetry-events-dlq` dead-letter queue for inspection and replay. Create that queue (`npx wrangler queues create gms-mcp-telemetry-events-dlq`) before deploying this configuration (and `gms-mcp-telemetry-events-staging` / `gms-mcp-telemetry-events-staging-dlq` plus `gms-mcp-telemetry-staging` R2 bucket for staging). Workers observability is enabled with 100%-sampled structured console logs (`head_sampling_rate: 1`); invocation logs, which carry request metadata and IPs, stay off. Every archive manifest/object read, retention preview/execute, 401 authentication failure, 429 rate-limit/budget hit, 403 forbidden host, 503 protection outage, and scheduled failure emits a structured JSON log line without tokens, IPs, or raw event bodies. Optional real-time webhook delivery is controlled by the `SECURITY_ALERT_WEBHOOK_URL` secret, and the Cloudflare account notification policies for Worker deployments, Worker error rates, and DLQ backlog are declared in `services/telemetry/notifications.json`. Recent daily aggregates are refreshed across the offline-client acceptance window so late events and retries are counted correctly. See [Cloudflare's retry-limit behavior](https://developers.cloudflare.com/queues/configuration/dead-letter-queues/).

Authenticated `GET /v1/admin/retention` previews cutoff dates/counts without reading event bodies. `POST` deletes only that expired population. Both require a retention-only temporary credential of the form `<expiry-unix-milliseconds>.<64-lowercase-hex-random-characters>`; archive export credentials grant no maintenance authority. Preview, explicitly authorize the exact deletion scope, execute, and read back a zero-expired preview. Allow credential propagation before retrying authorization, and remove the temporary credential after use. Never retrieve or publish production raw events for validation. Retention deletion is permanent; code rollback cannot restore deleted data.

For a bad deployment, use `npx wrangler deployments list --name gms-mcp-telemetry-ingest`, identify the last verified version, then use `npx wrangler rollback <version-id>` only with authorization. Verify the domain route and bindings afterward. Keep the current security/retention fixes unless the rollback is necessary to restore service.

## Security incident response runbook

Use this runbook if a published `gms-mcp` release is compromised or severely broken, a telemetry or CI credential leaks, or an unauthorized Worker deployment occurs.

### 1. Poisoned or vulnerable PyPI release
1. **Yank the affected release on PyPI** immediately (PyPI project -> Manage -> Releases -> Options -> Yank) with a clear reason naming the replacement version or advisory.
2. **If publication credentials or GitHub Actions were compromised**, revoke the PyPI Trusted Publisher entry in PyPI project settings (`Publishing`), disable the affected GitHub Actions workflow, and review recent workflow runs and branch protection audit logs.
3. **Cut a clean fix release** from a verified commit through `dev` -> `pre-release` -> `main` once repository integrity is confirmed.

### 2. Leaked telemetry credentials (`TELEMETRY_ARCHIVE_TOKEN`, `TELEMETRY_RETENTION_TOKEN`, `SECURITY_ALERT_WEBHOOK_URL`)
1. **Generate a fresh random credential** (at least 32 bytes of hex/base64url entropy) outside any git checkout.
2. **Rotate on Cloudflare** in `services/telemetry`:
   - `npx wrangler secret put TELEMETRY_ARCHIVE_TOKEN` (and `--env staging` if shared/affected)
   - For temporary retention tokens, remove immediately with `npx wrangler secret delete TELEMETRY_RETENTION_TOKEN`
3. **Update authorized consumers** (such as the Mac mini archive job credential file outside the repo).
4. **Verify rotation:** confirm the previous token returns `401` (and emits `security_auth_failed` in Workers Logs) and the new token succeeds for an authorized manifest read.
5. **Scope exposure:** inspect Workers Logs for `admin_archive_manifest`, `admin_archive_object`, `admin_retention`, and `security_auth_failed`, plus Cloudflare Account Audit Logs for secret or deployment changes.

### 3. Bad or unauthorized telemetry Worker deployment
1. Run `npx wrangler deployments list --name gms-mcp-telemetry-ingest` and inspect the latest version ID, author, and timestamp.
2. Roll back to the last verified version with `npx wrangler rollback <version-id>`.
3. Verify `curl -fsS https://gms-mcp-telemetry.ampersandgamestudios.com/health`, bindings, routes, and Cloudflare Account Audit Logs.
4. Rotate any Cloudflare API tokens or OAuth sessions suspected of compromise.

### 4. Compromised CI or GameMaker licensing secrets
1. Rotate `GAMEMAKER_ACCESS_KEY` inside the branch-restricted `gamemaker-ci` GitHub environment (never store it at repository scope).
2. Inspect recent `CI` and `Publish` workflow runs for unexpected branch refs or artifact uploads.

### 5. User notification and disclosure
1. Open or update a **GitHub Security Advisory** under `Ampersand-Game-Studios/gms-mcp` -> Security -> Advisories (request a CVE if warranted).
2. Publish the advisory once the fixed PyPI release is live and verified, including affected versions, impact, and upgrade command (`gms upgrade`).
3. Record the security fix in `CHANGELOG.md`.
