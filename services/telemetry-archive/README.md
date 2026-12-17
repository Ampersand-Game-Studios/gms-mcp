# Telemetry archive job

Copies each week of telemetry (raw event files and daily aggregates) from the telemetry
service's archive endpoints to the Ampersand Shared Drive, the only copy outside Cloudflare.
Raw events stay in R2 for 90 days, so a week has to be archived before then.

Every raw event loses its `session_id` and `install_hash` before it is bundled, so the archive
holds no identifiers and is kept indefinitely. A raw object that is not gzipped NDJSON stops its
week from uploading rather than going out unchecked. Each cleaned manifest lists the removed
fields under `identifiers_removed` and records the cleaned objects' sizes.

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
~/.local/share/gms-mcp-telemetry-archive/current/run.sh --strip-archived   # remove identifiers from weeks archived before stripping
```

`--strip-archived` rewrites, in place, every week on the Drive whose manifest has no
`identifiers_removed`: bundle first, manifest last, so an interrupted run is finished by the next.

`--check-restore` downloads the week's bundle and manifest from the Drive into a temporary
folder, unpacks the bundle and checks that every object in the manifest is there with its size.

Tests: `cli/tests/python/test_telemetry_archive.py`.
