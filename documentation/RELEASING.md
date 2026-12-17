# Release and operation contract

Work on `dev`, then promote `dev` → `pre-release` → `main`. A successful push-triggered CI run on these branches can publish to PyPI automatically. Manual CI dispatch does not publish. Do not push merely to test unless publication is authorized.

## Required release evidence

Install only the committed dependencies with `uv sync --frozen --all-extras`. Run:

```sh
uv run --frozen python3 scripts/generate_quality_reports.py
uv run --frozen python3 -m pytest cli/tests/python/test_final_verification.py
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pyright
```

`scripts/generate_quality_reports.py` runs the full pytest suite in parallel (`pytest -n auto`) with coverage, validates MCP tool registration parity, and enforces the coverage gates: 85% overall statements, 50% per module, and 75% measured branches. For a fast full-suite run without coverage, use `uv run --frozen python3 cli/tests/python/run_all_tests.py`. `cli/tests/python/test_final_verification.py` is excluded from default pytest collection so full-suite runs do not execute its child suites twice; run it explicitly as the standalone release gate, where missing, empty, all-skipped, or failed required child suites block it. Test-source mentions are not executed MCP evidence.

CI runs the full Python suite in parallel across Linux (Python 3.11, 3.12 with coverage and wheel/package verification, and 3.13), Windows (Python 3.11 and 3.13, plus Windows MCP tool smoke), and macOS (full suite on Python 3.12 plus macOS runner, session, and process-safety suites on Python 3.11 and 3.13). Licensed GameMaker certification requires both synthetic fixture families (`gm-2024` with runtime `2024.14.4.268`, `gm-2026-lts` with runtime `2026.1.1.30`) on all three host platforms. Each report must pass every semantic check, match the exact clean release commit, and use identical fixture source hashes across hosts. Missing or skipped certification blocks publication. Licensing is isolated in the branch-restricted `gamemaker-ci` environment and cleaned up after each job.

```sh
uv run --frozen python3 scripts/verify_release_certification.py build/release-certification \
  --expected linux-gm-2024 linux-gm-2026-lts windows-gm-2024 windows-gm-2026-lts macos-gm-2024 macos-gm-2026-lts \
  --expected-revision "$(git rev-parse HEAD)"
uv run --frozen python3 scripts/build_release.py --output-dir dist
```

The build uses locked build-backend tooling without an unlocked isolated environment, normalizes archive metadata to the source commit timestamp, builds twice, and requires byte-identical artifacts. Both builds and downloaded publication artifacts pass the package privacy allowlist. Existing output files are never deleted or overwritten. PyPI upload uses the pinned Trusted Publishing action only; the obsolete manual first-upload scripts were removed.

## Telemetry operation

The maintained Worker source, lockfile, tests, and deployment configuration are in `services/telemetry`. This replaces the missing local operations source recovered from the deployed `gms-mcp-telemetry-ingest` Worker. Runtime bindings continue to use the existing queue, R2 bucket, domain, and daily schedule; secrets are not included in source or distributions.

Before deployment, run `npm ci`, `npm run check`, `npm test`, `npm audit`, `npx wrangler whoami`, and `npx wrangler deploy --dry-run` in that directory. Deploy only to the configured account and read back `/health`, deployment version, bindings, and schedules. Preserve the archive credential unless rotation is authorized; for a rotation, update every archive consumer, verify authenticated export, and keep credentials outside the checkout.

The server validates closed metadata schemas, bounds both compressed and decompressed input, and revalidates queued events against the time they were received, so delayed deliveries already charged to the budget are not dropped. The schema lives in `services/telemetry/src/event-schema.json`; the Python client mirrors it (a parity test keeps them identical), and the client discards a batch the service rejects with a non-retryable 4xx so one bad event cannot block later uploads. Each consumer invocation writes one raw object per event day (`raw/YYYY/MM/DD/batch-<id>.ndjson.gz`, keyed by the delivered message IDs so redelivery rewrites the same object); aggregates de-duplicate by event ID, so client resends in a different batch are counted once. Raw events are retained for 90 UTC days and identifier-free aggregates for 24 calendar months. The archive job (`services/telemetry-archive`) keeps daily aggregates and pseudonymized events long term. Every bundle uses fresh random session and event IDs, drops install hashes and replaces event timestamps with milliseconds since the first observed session event in that bundle. See the [archive format](../services/telemetry-archive/README.md). The daily schedule runs aggregation and retention independently: either can fail without stopping the other, and failures are logged and fail the run. Aggregation only re-reads days with raw objects uploaded since that day's last rollup. Cleanup traverses all expired dates, including missed scheduled runs; malformed or unrelated object keys are not deleted. The archive manifest returns at most `limit` (default and maximum 10,000) objects per page plus a `next_cursor` to pass back as `cursor`.

Ingestion requires JSON and a Cloudflare connection address. Before parsing, native rate-limit bindings allow approximately 60 requests per IP per minute and 300 requests per Cloudflare location per minute. Client-supplied forwarding headers and session/install IDs do not control these limits. The batch envelope rejects unknown keys, malformed send times, and duplicate IDs; event types must match their surface, and diagnostic categories and version formats are checked. IP addresses are used only by Cloudflare's rate limiter and never enter the telemetry queue or stored event data.

The single `IngestBudget` Durable Object applies atomic global limits of 300 accepted batches per UTC minute and 50,000 accepted events per UTC day. Its fixed counter record persists across Worker deployments and stores no request metadata. Each client network (IPv4 /24 or IPv6 /48) also has a 5,000-event daily share, checked first, in its own object named by a digest that changes every UTC day; that object holds only a counter and erases itself at the end of the day. Quota is reserved before queue submission, including failed submissions, to bound downstream growth conservatively. A protection outage returns 503 without enqueueing; exhausted quotas return 429 with `Retry-After`. Existing clients retain their bounded spool after upload failure. These limits bound ingestion, not total Cloudflare billing, and a public client cannot prove that an event describes genuine usage.

Retention is evaluated by UTC object-date prefixes: the cutoff day itself and all earlier dates expire. Raw retention keeps the last 90 UTC dates including the current day; aggregate cutoff calculation uses calendar months, not a 31-day approximation. The preview reports those exact cutoff dates before deletion.

Telemetry is optional, best-effort analytics, not a durable business-event store. The queue retains pending deliveries for 24 hours and retries failed consumption three times, then moves the messages to the `gms-mcp-telemetry-events-dlq` dead-letter queue for inspection and replay. Create that queue (`npx wrangler queues create gms-mcp-telemetry-events-dlq`) before deploying this configuration. Workers observability is enabled with console logs only; invocation logs, which carry request metadata, stay off. Recent daily aggregates are refreshed across the offline-client acceptance window so late events and retries are counted correctly. See [Cloudflare's retry-limit behavior](https://developers.cloudflare.com/queues/configuration/dead-letter-queues/).

Authenticated `GET /v1/admin/retention` previews cutoff dates/counts without reading event bodies. `POST` deletes only that expired population. Both require a retention-only temporary credential of the form `<expiry-unix-milliseconds>.<64-lowercase-hex-random-characters>`; archive export credentials grant no maintenance authority. Preview, explicitly authorize the exact deletion scope, execute, and read back a zero-expired preview. Allow credential propagation before retrying authorization, and remove the temporary credential after use. Never retrieve or publish production raw events for validation. Retention deletion is permanent; code rollback cannot restore deleted data.

For a bad deployment, use `npx wrangler deployments list --name gms-mcp-telemetry-ingest`, identify the last verified version, then use `npx wrangler rollback <version-id>` only with authorization. Verify the domain route and bindings afterward. Keep the current security/retention fixes unless the rollback is necessary to restore service.
