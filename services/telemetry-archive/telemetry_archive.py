#!/usr/bin/env python3
"""Copy each week of telemetry from the service's archive endpoints to the Shared Drive.

Replace event and session IDs per bundle, drop install hashes and keep only relative event times. Runs daily from launchd (see install.sh). Every complete Monday-Sunday UTC week still inside
raw retention is archived unless its manifest on the Drive was uploaded after the week settled,
so a missed or failed week is retried on the next run and a recent week is refreshed until late
events can no longer reach it. Failures email TELEMETRY_ALERT_ACCOUNT through gws-account.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


DEFAULT_BASE_URL = "https://gms-mcp-telemetry.ampersandgamestudios.com"
DEFAULT_DRIVE_REMOTE = "ampersand-drive"
DEFAULT_DRIVE_PATH = "Ampersand Game Studios/Projects/GMS MCP/GMS MCP telemetry"
DEFAULT_ARCHIVE_PREFIX = "gms-mcp-telemetry-archive"
DEFAULT_RCLONE_BIN = "rclone"
DEFAULT_GWS_ACCOUNT_BIN = "gws-account"
# Must match the telemetry service's RAW_RETENTION_DAYS: weeks older than this have lost raw events.
DEFAULT_RAW_RETENTION_DAYS = 90
# The service accepts events up to seven days old under their own date and, at 02:15 UTC each
# day, rebuilds the aggregates of the eight days before. A week can change until then, so an
# archive counts as final only when it was uploaded this many days after the week's Sunday.
SETTLE_DAYS = 9
TIMEOUT_SECONDS = 60
ARCHIVE_USER_AGENT = "curl/8.7.1"

# A request is tried this many times; the waits between tries double from RETRY_BASE_SECONDS.
REQUEST_ATTEMPTS = 5
RETRY_BASE_SECONDS = 2.0
RETRYABLE_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}

ARCHIVE_VERSION = 2
SESSION_FILE = "sessions/events.ndjson.gz"
USAGE_FIELDS = {
    "schema_version",
    "surface",
    "event_type",
    "action",
    "tool_name",
    "tool_family",
    "result",
    "error_family",
    "duration_ms",
    "duration_bucket",
    "execution_mode",
    "gms_mcp_version",
    "os_family",
    "python_version",
    "interactive",
    "ci",
    "test_env",
}


class _RefuseRedirects(HTTPRedirectHandler):
    """The archive endpoints never redirect; following one would send the bearer token to its target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, f"redirect to {newurl} refused", headers, fp)


_OPENER = build_opener(_RefuseRedirects)


def urlopen(request: Request, timeout: float):
    return _OPENER.open(request, timeout=timeout)


@dataclass(frozen=True)
class ArchiveRange:
    start_date: date
    end_date: date

    @property
    def label(self) -> str:
        return f"{self.start_date:%Y%m%d}-{self.end_date:%Y%m%d}"


def previous_week_range(today: date | None = None) -> ArchiveRange:
    current = today or datetime.now(timezone.utc).date()
    this_monday = current - timedelta(days=current.weekday())
    end_date = this_monday - timedelta(days=1)
    start_date = end_date - timedelta(days=6)
    return ArchiveRange(start_date=start_date, end_date=end_date)


def weeks_to_catch_up(today: date, retention_days: int) -> list[ArchiveRange]:
    """Every complete Monday-Sunday week, oldest first, that still has raw events in storage."""
    latest = previous_week_range(today)
    oldest_kept = today - timedelta(days=retention_days)
    weeks: list[ArchiveRange] = []
    week = latest
    while week.end_date >= oldest_kept:
        weeks.append(week)
        week = ArchiveRange(week.start_date - timedelta(days=7), week.end_date - timedelta(days=7))
    return weeks[::-1]


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def optional_env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _fetch(request: Request, what: str) -> bytes:
    """Read a response body, retrying dropped connections, timeouts and 5xx/429 with backoff."""
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace") or str(error.reason)
            if error.code not in RETRYABLE_HTTP_STATUSES or attempt == REQUEST_ATTEMPTS:
                raise RuntimeError(f"{what} failed ({error.code}): {detail}") from error
            reason = f"HTTP {error.code}"
        except (http.client.HTTPException, OSError) as error:
            # URLError, RemoteDisconnected, SSL EOF, connection resets and timeouts are all transient.
            if attempt == REQUEST_ATTEMPTS:
                raise RuntimeError(f"{what} failed after {attempt} attempts: {error}") from error
            reason = str(error) or type(error).__name__
        delay = RETRY_BASE_SECONDS * 2 ** (attempt - 1)
        print(f"{what} failed ({reason}); retrying in {delay:g}s ({attempt}/{REQUEST_ATTEMPTS})", file=sys.stderr)
        time.sleep(delay)
    raise AssertionError("unreachable")


def request_json(base_url: str, token: str, path: str, params: dict[str, str]) -> dict:
    url = f"{base_url.rstrip('/')}{path}?{urlencode(params)}"
    request = Request(
        url,
        headers={
            "authorization": f"Bearer {token}",
            "accept": "application/json",
            "user-agent": ARCHIVE_USER_AGENT,
        },
    )
    return json.loads(_fetch(request, "Archive request").decode("utf-8"))


def fetch_manifest(base_url: str, token: str, archive_range: ArchiveRange) -> dict:
    """Fetch every page of the manifest for a range and join them into one manifest."""
    params = {
        "start_date": archive_range.start_date.isoformat(),
        "end_date": archive_range.end_date.isoformat(),
    }
    manifest = request_json(base_url, token, "/v1/archive/manifest", params)
    objects = list(manifest.get("objects", []))
    seen_cursors: set[str] = set()
    cursor = manifest.get("next_cursor")
    while cursor:
        if cursor in seen_cursors:
            raise RuntimeError(f"Archive manifest repeated cursor {cursor}")
        seen_cursors.add(cursor)
        page = request_json(base_url, token, "/v1/archive/manifest", {**params, "cursor": cursor})
        objects.extend(page.get("objects", []))
        cursor = page.get("next_cursor")
    manifest["objects"] = objects
    manifest["object_count"] = len(objects)
    manifest["next_cursor"] = None
    return manifest


def safe_object_path(destination_root: Path, key: str) -> Path:
    """Where an object key is saved under destination_root; keys that could leave it are refused."""
    parts = PurePosixPath(key).parts
    if (
        not parts
        or key.startswith("/")
        or "\\" in key
        or "\0" in key
        or any(part in ("", ".", "..") or ":" in part for part in parts)
    ):
        raise RuntimeError(f"Archive manifest has an unsafe object key: {key!r}")
    destination = destination_root.joinpath(*parts)
    if not destination.resolve().is_relative_to(destination_root.resolve()):
        raise RuntimeError(f"Archive manifest has an unsafe object key: {key!r}")
    return destination


def download_object(base_url: str, token: str, key: str, destination_root: Path) -> Path:
    destination = safe_object_path(destination_root, key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = f"{base_url.rstrip('/')}/v1/archive/object?{urlencode({'key': key})}"
    request = Request(
        url,
        headers={
            "authorization": f"Bearer {token}",
            "user-agent": ARCHIVE_USER_AGENT,
        },
    )
    destination.write_bytes(_fetch(request, f"Object download for {key}"))
    return destination


def read_events(path: Path) -> list[dict]:
    try:
        text = gzip.decompress(path.read_bytes()).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError) as error:
        raise RuntimeError(f"{path.name} is not gzipped UTF-8 text") from error
    events = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            event = json.loads(line)
            if not isinstance(event, dict):
                raise RuntimeError(f"{path.name} line {number} is not an event object")
            events.append(event)
    return events


def archive_events(events: list[dict]) -> list[dict]:
    """Group across all batches in a range. Never persist the lookup tables or clock origins."""
    sessions: dict[str, str] = {}
    event_ids: dict[str, str] = {}
    starts: dict[str, datetime] = {}
    pending = []
    for event in events:
        if event.keys() - USAGE_FIELDS - {"timestamp", "session_id", "event_id", "install_hash"}:
            raise RuntimeError("Unknown telemetry field; review before archiving")
        if any(not isinstance(value, (str, int)) for key, value in event.items() if key in USAGE_FIELDS):
            raise RuntimeError("Unexpected telemetry field type")
        for field in ("session_id", "event_id", "timestamp"):
            if not isinstance(event.get(field), str) or not event[field]:
                raise RuntimeError(f"Missing {field}; recover original events before archiving")
        session, identifier = event["session_id"], event["event_id"]
        stamp = datetime.fromisoformat(event["timestamp"])
        if stamp.tzinfo is None:
            raise RuntimeError("Event timestamp has no timezone")
        if session not in sessions:
            sessions[session] = uuid.uuid4().hex
        if identifier not in event_ids:
            event_ids[identifier] = uuid.uuid4().hex
        starts[session] = min(stamp, starts.get(session, stamp))
        pending.append((session, identifier, stamp, event))

    rows = []
    for session, identifier, stamp, event in pending:
        row = {key: value for key, value in event.items() if key in USAGE_FIELDS}
        row["session_id"] = sessions[session]
        row["event_id"] = event_ids[identifier]
        row["elapsed_ms"] = (stamp - starts[session]) // timedelta(milliseconds=1)
        rows.append(row)
    # Random session order avoids retaining the original cross-session timeline.
    return sorted(rows, key=lambda row: (row["session_id"], row["elapsed_ms"]))


def prepare_archive(source: Path, output: Path, manifest: dict) -> None:
    """Build a separate, closed output tree. No source batch keys or upload times survive."""
    files = {path.relative_to(source).as_posix(): path for path in source.rglob("*") if path.is_file()}
    expected = object_keys(manifest)
    if sorted(files) != sorted(expected) or len(expected) != len(manifest["objects"]):
        raise RuntimeError("Bundle contents do not match the source manifest")
    events: list[dict] = []
    objects = []
    for key, path in sorted(files.items()):
        if key.startswith("raw/") and key.endswith(".ndjson.gz"):
            events.extend(read_events(path))
        elif key.startswith("aggregates/"):
            dest = safe_object_path(output, key)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
            objects.append({"key": key, "size": dest.stat().st_size})
        else:
            raise RuntimeError(f"Refusing to archive {key}: unexpected object type")

    rows = archive_events(events)
    if rows:
        path = output / SESSION_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
        if read_events(path) != rows:
            raise RuntimeError("Session archive round trip failed")
        objects.append({"key": SESSION_FILE, "size": path.stat().st_size})
    elif any(key.startswith("raw/") for key in files):
        raise RuntimeError("No readable events in raw objects")
    manifest.pop("identifiers_removed", None)
    manifest.update(
        archive_version=ARCHIVE_VERSION,
        objects=objects,
        object_count=len(objects),
        event_count=len(rows),
        session_count=len({row["session_id"] for row in rows}),
    )


def create_bundle(source_root: Path, bundle_path: Path, *, recovery: dict | None = None) -> None:
    # A migration may stop after the bundle upload but before the matching manifest goes up.
    headers = {"GMS.migration": json.dumps(recovery)} if recovery else {}
    with tarfile.open(bundle_path, "w:gz", pax_headers=headers) as archive:
        for path in sorted(source_root.rglob("*")):
            if path.is_file():
                member = tarfile.TarInfo(path.relative_to(source_root).as_posix())
                member.size = path.stat().st_size
                with path.open("rb") as stream:
                    archive.addfile(member, stream)


def run_rclone(rclone_bin: str, *args: str) -> str:
    result = subprocess.run(
        [rclone_bin, *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return result.stdout


def ensure_drive_folder(rclone_bin: str, drive_remote: str, drive_path: str) -> None:
    run_rclone(rclone_bin, "mkdir", f"{drive_remote}:{drive_path}")


def list_drive_files(rclone_bin: str, drive_remote: str, drive_path: str) -> dict[str, date]:
    """Every file in the Drive folder, with the UTC date it was last uploaded."""
    output = run_rclone(
        rclone_bin,
        "lsf",
        "--files-only",
        "--format",
        "tp",
        "--separator",
        ";",
        "--time-format",
        "unix",
        f"{drive_remote}:{drive_path}",
    )
    files: dict[str, date] = {}
    for line in output.splitlines():
        stamp, _, name = line.strip().partition(";")
        if name:
            files[name] = datetime.fromtimestamp(int(stamp), timezone.utc).date()
    return files


def is_settled(week: ArchiveRange, archived_on: date | None) -> bool:
    """Whether a week was archived after late events could no longer change it."""
    return archived_on is not None and archived_on >= week.end_date + timedelta(days=SETTLE_DAYS)


def upload_to_drive(rclone_bin: str, drive_remote: str, drive_path: str, local_path: Path) -> None:
    destination = f"{drive_remote}:{drive_path.rstrip('/')}/{local_path.name}"
    run_rclone(rclone_bin, "copyto", str(local_path), destination, "--checksum")
    with tempfile.TemporaryDirectory() as verify:
        copy = Path(verify) / local_path.name
        run_rclone(rclone_bin, "copyto", destination, str(copy))
        if copy.read_bytes() != local_path.read_bytes():
            raise RuntimeError(f"Upload verification failed for {local_path.name}")


def object_keys(manifest: dict) -> list[str]:
    keys: list[str] = []
    for item in manifest.get("objects", []):
        if isinstance(item, str):
            keys.append(item)
        elif isinstance(item, dict):
            key = item.get("key")
            if isinstance(key, str) and key:
                keys.append(key)
    return keys


def manifest_name(prefix: str, archive_range: ArchiveRange) -> str:
    return f"{prefix}-{archive_range.label}-manifest.json"


def archive_week(
    archive_range: ArchiveRange,
    *,
    base_url: str,
    token: str,
    rclone_bin: str,
    drive_remote: str,
    drive_path: str,
    prefix: str,
) -> None:
    manifest = fetch_manifest(base_url, token, archive_range)
    keys = object_keys(manifest)

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        download_root = temp_root / "download"
        download_root.mkdir(parents=True, exist_ok=True)

        for key in keys:
            download_object(base_url, token, key, download_root)
        output = temp_root / "archive"
        prepare_archive(download_root, output, manifest)

        # The manifest goes up last: its presence on the Drive marks the week as archived.
        if keys:
            bundle_path = temp_root / f"{prefix}-{archive_range.label}.tar.gz"
            create_bundle(output, bundle_path)
            upload_to_drive(rclone_bin, drive_remote, drive_path, bundle_path)
            print(f"Uploaded archive bundle: {bundle_path.name}")
        else:
            print(f"No telemetry objects found for {archive_range.label}; uploading the manifest only.")

        manifest_path = temp_root / manifest_name(prefix, archive_range)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        upload_to_drive(rclone_bin, drive_remote, drive_path, manifest_path)
        print(f"Uploaded manifest: {manifest_path.name}")


def strip_archived(*, rclone_bin: str, drive_remote: str, drive_path: str, prefix: str) -> list[str]:
    """Migrate older archives. A missing original session must be recovered, never inferred."""
    archived = list_drive_files(rclone_bin, drive_remote, drive_path)
    source = f"{drive_remote}:{drive_path.rstrip('/')}"
    suffix = "-manifest.json"
    labels = sorted(
        name.removeprefix(f"{prefix}-").removesuffix(suffix)
        for name in archived
        if name.startswith(f"{prefix}-") and name.endswith(suffix)
    )
    cleaned = 0
    failed: list[str] = []
    for label in labels:
        bundle_name = f"{prefix}-{label}.tar.gz"
        manifest_file = f"{prefix}-{label}{suffix}"
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_root = Path(temp_dir)
                manifest_path = temp_root / manifest_file
                run_rclone(rclone_bin, "copyto", f"{source}/{manifest_file}", str(manifest_path))
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("archive_version") == ARCHIVE_VERSION:
                    if manifest["objects"] and bundle_name not in archived:
                        raise RuntimeError("Missing migrated bundle")
                    continue
                restored = temp_root / "restored"
                restored.mkdir()
                recovery = None
                original_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                if bundle_name in archived:
                    original = temp_root / "original.tar.gz"
                    run_rclone(rclone_bin, "copyto", f"{source}/{bundle_name}", str(original))
                    with tarfile.open(original, "r:gz") as archive:
                        members = archive.getmembers()
                        if any(not m.isfile() and not m.isdir() for m in members):
                            raise RuntimeError("Unexpected link or device in archive")
                        archive.extractall(restored, filter="data")
                        if "GMS.migration" in archive.pax_headers:
                            recovery = json.loads(archive.pax_headers["GMS.migration"])
                if recovery is not None:
                    if (
                        recovery["source"] != original_digest
                        or recovery["manifest"]["archive_version"] != ARCHIVE_VERSION
                    ):
                        raise RuntimeError("Unexpected migration metadata")
                    manifest = recovery["manifest"]
                for item in manifest["objects"]:
                    path = safe_object_path(restored, item["key"])
                    if not path.is_file() or path.stat().st_size != item["size"]:
                        raise RuntimeError("Missing or damaged source object")
                output = temp_root / "archive"
                if recovery is None:
                    prepare_archive(restored, output, manifest)
                if recovery is None and manifest["event_count"]:
                    bundle_path = temp_root / bundle_name
                    create_bundle(output, bundle_path, recovery={"source": original_digest, "manifest": manifest})
                    upload_to_drive(rclone_bin, drive_remote, drive_path, bundle_path)
                # rclone preserves modification times. Migration is not a new export:
                # keep the service snapshot date used by is_settled for late deliveries.
                snapshot = manifest_path.stat().st_mtime_ns
                manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                os.utime(manifest_path, ns=(snapshot, snapshot))
                upload_to_drive(rclone_bin, drive_remote, drive_path, manifest_path)
                cleaned += 1
                print(f"Migrated {label}")
        except (
            RuntimeError,
            subprocess.CalledProcessError,
            ValueError,
            KeyError,
            TypeError,
            OSError,
            tarfile.TarError,
        ) as error:
            print(f"Migrating {label} failed: {error}", file=sys.stderr)
            failed.append(f"{label}: {error}")
    print(f"Migrated {cleaned} archived week(s); {len(labels) - cleaned - len(failed)} already clean.")
    return failed


def check_restore(label: str | None, *, rclone_bin: str, drive_remote: str, drive_path: str, prefix: str) -> list[str]:
    """Restore one archived week from the Drive into a temporary folder and compare it with its manifest.

    Returns the problems found; an empty list means every object in the manifest came back with its size.
    """
    archived = list_drive_files(rclone_bin, drive_remote, drive_path)
    bundles = sorted(name for name in archived if name.startswith(f"{prefix}-") and name.endswith(".tar.gz"))
    if label is None:
        if not bundles:
            return ["No archive bundles on the Drive."]
        label = bundles[-1].removeprefix(f"{prefix}-").removesuffix(".tar.gz")
    bundle_name = f"{prefix}-{label}.tar.gz"
    manifest_file = f"{prefix}-{label}-manifest.json"
    if manifest_file not in archived:
        return [f"{manifest_file} is not on the Drive."]

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        source = f"{drive_remote}:{drive_path.rstrip('/')}"
        run_rclone(rclone_bin, "copyto", f"{source}/{manifest_file}", str(temp_root / manifest_file))
        manifest = json.loads((temp_root / manifest_file).read_text(encoding="utf-8"))
        expected = {
            item["key"]: item.get("size")
            for item in manifest.get("objects", [])
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
        if not expected:
            print(f"Restore check {label}: the manifest lists no objects.")
            return []
        if bundle_name not in archived:
            return [f"{bundle_name} is missing but its manifest lists {len(expected)} object(s)."]

        run_rclone(rclone_bin, "copyto", f"{source}/{bundle_name}", str(temp_root / bundle_name))
        restored = temp_root / "restored"
        with tarfile.open(temp_root / bundle_name, "r:gz") as archive:
            archive.extractall(restored, filter="data")

        problems: list[str] = []
        for key, size in sorted(expected.items()):
            path = restored / key
            if not path.is_file():
                problems.append(f"{key} is in the manifest but not in the bundle.")
            elif isinstance(size, int) and size and path.stat().st_size != size:
                problems.append(f"{key} restored with {path.stat().st_size} bytes, manifest says {size}.")
        if not problems:
            print(f"Restore check {label}: all {len(expected)} object(s) restored with matching sizes.")
        return problems


def send_alert(subject: str, body: str) -> None:
    """Email the alert account from itself. Does nothing when TELEMETRY_ALERT_ACCOUNT is unset."""
    account = os.environ.get("TELEMETRY_ALERT_ACCOUNT", "").strip()
    if not account:
        print("TELEMETRY_ALERT_ACCOUNT is not set; no alert sent.", file=sys.stderr)
        return
    message = EmailMessage()
    message["To"] = account
    message["From"] = account
    message["Subject"] = subject
    message.set_content(body)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    gws_account = optional_env("GWS_ACCOUNT_BIN", DEFAULT_GWS_ACCOUNT_BIN)
    try:
        subprocess.run(
            [
                gws_account,
                account,
                "gmail",
                "users",
                "messages",
                "send",
                "--params",
                json.dumps({"userId": "me"}),
                "--json",
                json.dumps({"raw": raw}),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        print(f"Alert sent to {account}: {subject}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", "") or ""
        print(f"Alert to {account} failed: {error} {detail}".strip(), file=sys.stderr)


def main(argv: list[str] | None = None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive telemetry weeks to the Shared Drive.")
    parser.add_argument(
        "--start-date",
        help="Start date in YYYY-MM-DD. With either date, only that range is archived "
        "(default: every week inside raw retention not yet archived after it settled).",
    )
    parser.add_argument("--end-date", help="End date in YYYY-MM-DD (default: previous Sunday).")
    parser.add_argument("--archive-prefix", default=DEFAULT_ARCHIVE_PREFIX, help="Prefix for uploaded bundle names.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List the weeks that would be archived and their objects; download and upload nothing.",
    )
    parser.add_argument(
        "--check-restore",
        nargs="?",
        const="",
        metavar="LABEL",
        help="Restore an archived week (YYYYMMDD-YYYYMMDD, default the newest) from the Drive and "
        "compare it with its manifest.",
    )
    parser.add_argument(
        "--strip-archived",
        action="store_true",
        help="Migrate old archives to bundle-local sessions and relative times.",
    )
    parser.add_argument("--test-alert", action="store_true", help="Send a test alert email and exit.")
    args = parser.parse_args(argv)

    if args.test_alert:
        send_alert("[test] GMS MCP telemetry archive alert", "This is a test of the telemetry archive alert.\n")
        return 0

    today = today or datetime.now(timezone.utc).date()
    drive_remote = optional_env("TELEMETRY_DRIVE_REMOTE", DEFAULT_DRIVE_REMOTE)
    drive_path = optional_env("TELEMETRY_DRIVE_PATH", DEFAULT_DRIVE_PATH)
    rclone_bin = optional_env("RCLONE_BIN", DEFAULT_RCLONE_BIN)

    if args.strip_archived:
        failed = strip_archived(
            rclone_bin=rclone_bin, drive_remote=drive_remote, drive_path=drive_path, prefix=args.archive_prefix
        )
        return 1 if failed else 0

    if args.check_restore is not None:
        problems = check_restore(
            args.check_restore or None,
            rclone_bin=rclone_bin,
            drive_remote=drive_remote,
            drive_path=drive_path,
            prefix=args.archive_prefix,
        )
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0

    base_url = optional_env("TELEMETRY_ARCHIVE_BASE_URL", DEFAULT_BASE_URL)
    token = required_env("TELEMETRY_ARCHIVE_TOKEN")
    retention_days = int(optional_env("TELEMETRY_RAW_RETENTION_DAYS", str(DEFAULT_RAW_RETENTION_DAYS)))

    if args.start_date or args.end_date:
        default_range = previous_week_range(today)
        archive_range = ArchiveRange(
            start_date=date.fromisoformat(args.start_date) if args.start_date else default_range.start_date,
            end_date=date.fromisoformat(args.end_date) if args.end_date else default_range.end_date,
        )
        if archive_range.end_date < archive_range.start_date:
            raise RuntimeError("End date must be on or after start date.")
        ranges = [archive_range]
    else:
        archived = list_drive_files(rclone_bin, drive_remote, drive_path)
        ranges = [
            week
            for week in weeks_to_catch_up(today, retention_days)
            if not is_settled(week, archived.get(manifest_name(args.archive_prefix, week)))
        ]
        if not ranges:
            print("Every week inside raw retention is archived and settled.")
            return 0

    if args.dry_run:
        for archive_range in ranges:
            manifest = fetch_manifest(base_url, token, archive_range)
            size = sum(item.get("size", 0) for item in manifest.get("objects", []) if isinstance(item, dict))
            print(f"Would archive {archive_range.label}: {len(object_keys(manifest))} object(s), {size} bytes")
        return 0

    ensure_drive_folder(rclone_bin, drive_remote, drive_path)
    failed: list[str] = []
    for archive_range in ranges:
        try:
            archive_week(
                archive_range,
                base_url=base_url,
                token=token,
                rclone_bin=rclone_bin,
                drive_remote=drive_remote,
                drive_path=drive_path,
                prefix=args.archive_prefix,
            )
        except (RuntimeError, subprocess.CalledProcessError, ValueError) as error:
            # Keep going: a failed week keeps its old manifest (or none), so the next run retries it.
            print(f"Archive of {archive_range.label} failed: {error}", file=sys.stderr)
            failed.append(f"{archive_range.label}: {error}")

    if failed:
        summary = f"{len(failed)} of {len(ranges)} week(s) not archived"
        print(f"{summary}: {', '.join(item.split(':', 1)[0] for item in failed)}", file=sys.stderr)
        oldest_kept = today - timedelta(days=retention_days)
        send_alert(
            f"GMS MCP telemetry archive: {summary}",
            f"{summary}. The next daily run retries them; raw events older than {oldest_kept} "
            "are already gone from R2.\n\n" + "\n".join(failed) + "\n",
        )
        return 1
    return 0


MANUAL_FLAGS = ("--dry-run", "--check-restore", "--strip-archived", "--test-alert", "-h", "--help")


def _run(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        return main(args)
    except Exception as error:
        # A scheduled run that crashes before any week ran (missing token, Drive unreachable) must alert
        # too; a manual check reports to its terminal instead.
        if not any(arg.startswith(MANUAL_FLAGS) for arg in args):
            send_alert("GMS MCP telemetry archive: run failed", f"{type(error).__name__}: {error}\n")
        raise


if __name__ == "__main__":
    raise SystemExit(_run())
