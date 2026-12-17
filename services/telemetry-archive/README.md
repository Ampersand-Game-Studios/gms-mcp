# Telemetry archive job

Stores daily aggregates and pseudonymized events long term. The service keeps raw events for
90 days, so each week needs to be archived while those events are available.

## Archive format

Version 2 preserves daily aggregates unchanged. When events are available, the bundle contains
one `sessions/events.ndjson.gz` file. Each build generates fresh random `session_id` and
`event_id` values. Group by session within one bundle and use event IDs to count retries
only once. Sessions spanning weeks are split. Never join these IDs across builds or ranges.

`elapsed_ms` is measured from the earliest observed event in that session in the bundle.
Tied times do not establish order. The job drops install hashes, absolute event timestamps,
source batch names and individual upload times. Unusual sequences or environments may still
be recognizable. The manifest records `archive_version`, row count (`event_count`, including
retries), `session_count` and output sizes. Missing session information or unknown event
fields stop publication of that week.

## Schedule

It runs daily at 03:30 from launchd on the Mac mini. Each run archives every complete
Monday–Sunday UTC week inside raw retention unless its manifest on the Drive was uploaded at
least 9 days after the week's Sunday. The service accepts events up to 7 days late and rebuilds
the last 8 days' aggregates each night, so a recent week is refreshed daily until it settles;
a missed or failed week is retried the next day. For each week the bundle is uploaded first and
the manifest last, so a manifest on the Drive means the week's bundle is complete.

The job does not follow redirects (the token would go with them) and refuses manifest object
keys that are absolute or contain `..`, so every download stays inside its temporary folder.

## Settings

`~/.config/gms-mcp/telemetry-archive.env` (not in git):

| Variable | |
|---|---|
| `TELEMETRY_ARCHIVE_TOKEN` | Bearer token for `/v1/archive/*` on the service. Required. |
| `TELEMETRY_ALERT_ACCOUNT` | Google account that gets an email from itself when a run fails, sent with `gws-account`. |
| `TELEMETRY_ARCHIVE_BASE_URL`, `TELEMETRY_DRIVE_REMOTE`, `TELEMETRY_DRIVE_PATH`, `TELEMETRY_RAW_RETENTION_DAYS`, `RCLONE_BIN`, `GWS_ACCOUNT_BIN` | Optional overrides. |

It also needs `python3`, `rclone` with the `ampersand-drive` remote, and `gws-account`.

## Install, upgrade and roll back

```sh
services/telemetry-archive/install.sh            # install this checkout's HEAD
services/telemetry-archive/install.sh <commit>   # install, or roll back to, that commit
```

Each commit is unpacked into `~/.local/share/gms-mcp-telemetry-archive/releases/<sha>`,
`current` points at the release launchd runs, and every run logs its commit first, so the log
shows which code archived each week. Log: `~/Library/Logs/gms-mcp-telemetry-archive.log`.

## Checks

```sh
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --dry-run          # weeks it would archive, nothing written
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --check-restore    # restore the newest week, compare with its manifest
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --check-restore 20261102-20261108
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --test-alert       # send a test alert email
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --strip-archived   # migrate older bundles to version 2
```

`--strip-archived` checks each older bundle against its manifest before replacing it.
If sessions were already stripped, verify that the original events are still available
and rebuild that range from the service before migrating. Never refresh expired ranges
from the service. They may have only totals left. Totals-only archives keep their data.
The job reads uploads back and compares bytes. If interrupted after a migration bundle
upload, rerun the command to recover the matching manifest from the bundle.

`--check-restore` downloads the week's bundle and manifest from the Drive into a temporary
folder, unpacks the bundle and checks that every object in the manifest is there with its size.

Tests: `cli/tests/python/test_telemetry_archive.py`.
