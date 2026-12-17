"""Tests for the telemetry archive job in services/telemetry-archive. Fake HTTP, rclone and gws; no network."""

from __future__ import annotations

import gzip
import http.client
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol
from email.message import Message
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

import pytest

ARCHIVE_DIR = Path(__file__).resolve().parents[3] / "services" / "telemetry-archive"
_spec = importlib.util.spec_from_file_location("telemetry_archive", ARCHIVE_DIR / "telemetry_archive.py")
assert _spec and _spec.loader
ta = importlib.util.module_from_spec(_spec)
sys.modules["telemetry_archive"] = ta
_spec.loader.exec_module(ta)

TODAY = date(2026, 12, 14)  # a Monday
DRIVE = "remote:folder"


def raw_event(key: str) -> dict:
    return {
        "timestamp": "2026-04-21T01:00:00Z",
        "event_id": key,
        "session_id": "a" * 32,
        "install_hash": "b" * 64,
        "tool_name": "gm_compile",
    }


def raw_object(*events: dict) -> bytes:
    return gzip.compress("".join(json.dumps(event) + "\n" for event in events).encode())


def object_body(key: str) -> bytes:
    return raw_object(raw_event(key)) if key.startswith("raw/") else f"data for {key}".encode()


def raw_events(data: bytes) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(data).decode().splitlines()]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeService:
    """The telemetry service's archive endpoints, with failures injected per URL."""

    def __init__(self, objects_by_week: dict[str, list[str]], page_size: int = 1000):
        self.objects_by_week = objects_by_week
        self.page_size = page_size
        self.failures: dict[str, list[BaseException]] = {}
        self.requests: list[str] = []

    def fail(self, marker: str, *errors: BaseException) -> None:
        self.failures[marker] = list(errors)

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.requests.append(url)
        for marker, errors in self.failures.items():
            if marker in url and errors:
                raise errors.pop(0)
        parsed = urlparse(url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if parsed.path == "/v1/archive/manifest":
            week = f"{query['start_date']}..{query['end_date']}"
            keys = self.objects_by_week.get(week, [])
            start = keys.index(query["cursor"]) + 1 if "cursor" in query else 0
            page = keys[start : start + self.page_size]
            more = start + self.page_size < len(keys)
            body = {
                "ok": True,
                "objects": [{"key": key, "size": 1} for key in page],
                "object_count": len(page),
                "next_cursor": page[-1] if more else None,
            }
            return FakeResponse(json.dumps(body).encode())
        if parsed.path == "/v1/archive/object":
            return FakeResponse(object_body(query["key"]))
        raise AssertionError(f"unexpected URL {url}")


class FakeDrive:
    """The Drive folder. Files given up front were uploaded long ago; uploads are stamped with `today`."""

    def __init__(self, files=()):
        self.files: dict[str, bytes] = {name: b"" for name in files}
        self.uploaded_on: dict[str, date] = {name: date(2030, 1, 1) for name in files}
        self.uploads: list[str] = []
        self.today = TODAY

    def __call__(self, rclone_bin, *args):
        if args[0] == "mkdir":
            return ""
        if args[0] == "lsf":
            assert args[1:8] == ("--files-only", "--format", "tp", "--separator", ";", "--time-format", "unix")
            days = {name: self.uploaded_on.get(name, date(2030, 1, 1)) for name in self.files}
            stamps = {
                name: int(datetime(day.year, day.month, day.day, 3, 30, tzinfo=timezone.utc).timestamp())
                for name, day in days.items()
            }
            return "".join(f"{stamps[name]};{name}\n" for name in sorted(self.files))
        if args[0] == "copyto" and args[1].startswith("remote:"):
            name = args[1].rsplit("/", 1)[-1]
            Path(args[2]).write_bytes(self.files[name])
            if name in self.uploaded_on:
                stamp = datetime.combine(self.uploaded_on[name], datetime.min.time(), timezone.utc).timestamp()
                os.utime(args[2], (stamp, stamp))
            return ""
        if args[0] == "copyto":
            local, destination = Path(args[1]), args[2]
            name = destination.rsplit("/", 1)[-1]
            self.files[name] = local.read_bytes()
            self.uploaded_on[name] = self.today
            self.uploads.append(name)
            return ""
        raise AssertionError(args)


class Week(Protocol):
    @property
    def start_date(self) -> date: ...
    @property
    def end_date(self) -> date: ...
    @property
    def label(self) -> str: ...


def week_key(week: Week) -> str:
    return f"{week.start_date.isoformat()}..{week.end_date.isoformat()}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TELEMETRY_ARCHIVE_TOKEN", "test-token")
    monkeypatch.setenv("TELEMETRY_ARCHIVE_BASE_URL", "https://telemetry.invalid")
    monkeypatch.setenv("TELEMETRY_DRIVE_REMOTE", "remote")
    monkeypatch.setenv("TELEMETRY_DRIVE_PATH", "folder")
    monkeypatch.delenv("TELEMETRY_ALERT_ACCOUNT", raising=False)
    monkeypatch.delenv("TELEMETRY_RAW_RETENTION_DAYS", raising=False)
    sleeps: list[float] = []
    monkeypatch.setattr(ta.time, "sleep", sleeps.append)
    return sleeps


class FakeGws:
    def __init__(self):
        self.sent: list[dict] = []

    def __call__(self, command, **kwargs):
        assert command[2:6] == ["gmail", "users", "messages", "send"]
        raw = json.loads(command[command.index("--json") + 1])["raw"]
        from email import message_from_bytes
        from base64 import urlsafe_b64decode

        message = message_from_bytes(urlsafe_b64decode(raw))
        self.sent.append(
            {
                "account": command[1],
                "to": message["To"],
                "subject": message["Subject"],
                "body": message.get_payload(),
            }
        )
        return subprocess.CompletedProcess(command, 0, "", "")


def install(monkeypatch, service: FakeService, drive: FakeDrive) -> None:
    monkeypatch.setattr(ta, "urlopen", service)
    monkeypatch.setattr(ta, "run_rclone", drive)


def bundle_members(drive: FakeDrive, week: Week) -> list[str]:
    data = drive.files[f"{ta.DEFAULT_ARCHIVE_PREFIX}-{week.label}.tar.gz"]
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        return sorted(archive.getnames())


def test_dropped_connection_is_retried(monkeypatch, env):
    last = ta.previous_week_range(TODAY)
    service = FakeService({week_key(last): ["raw/2026/12/07/a.ndjson.gz"]})
    service.fail(
        "a.ndjson.gz",
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        URLError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"),
    )
    drive = FakeDrive()
    install(monkeypatch, service, drive)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 0
    assert env == [2.0, 4.0]
    assert bundle_members(drive, last) == [ta.SESSION_FILE]


def test_persistent_failure_ends_with_a_clear_error_and_no_manifest(monkeypatch, env, capsys):
    last = ta.previous_week_range(TODAY)
    service = FakeService({week_key(last): ["raw/2026/12/07/a.ndjson.gz"]})
    service.fail("a.ndjson.gz", *[ConnectionResetError("reset")] * ta.REQUEST_ATTEMPTS)
    drive = FakeDrive()
    install(monkeypatch, service, drive)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 1
    assert drive.uploads == []
    err = capsys.readouterr().err
    assert (
        f"Archive of {last.label} failed: Object download for raw/2026/12/07/a.ndjson.gz failed after 5 attempts" in err
    )


def test_missed_weeks_inside_retention_are_caught_up(monkeypatch, env):
    weeks = ta.weeks_to_catch_up(TODAY, 90)
    assert weeks[-1] == ta.previous_week_range(TODAY)
    assert weeks[0] == ta.ArchiveRange(date(2026, 9, 14), date(2026, 9, 20))
    assert len(weeks) == 13

    done = {ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) for week in weeks[:10]}
    service = FakeService({week_key(week): [f"raw/{week.start_date:%Y/%m/%d}/x.ndjson.gz"] for week in weeks})
    drive = FakeDrive(done)
    install(monkeypatch, service, drive)

    assert ta.main([], today=TODAY) == 0
    archived = [name for name in drive.uploads if name.endswith("-manifest.json")]
    assert archived == [ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) for week in weeks[10:]]
    # Bundle first, manifest last, so a manifest on the Drive means the week is complete.
    assert drive.uploads[0].endswith(".tar.gz") and drive.uploads[1].endswith("-manifest.json")

    # The next day only the weeks late events can still reach are refreshed.
    drive.uploads.clear()
    drive.today = TODAY + timedelta(days=1)
    assert ta.main([], today=drive.today) == 0
    refreshed = [name for name in drive.uploads if name.endswith("-manifest.json")]
    assert refreshed == [ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) for week in weeks[-2:]]


def test_a_recent_week_is_refreshed_until_late_events_can_no_longer_reach_it(monkeypatch, env):
    week = ta.previous_week_range(TODAY)  # 7-13 Dec
    keys = ["raw/2026/12/13/a.ndjson.gz"]
    service = FakeService({week_key(week): keys})
    drive = FakeDrive()
    install(monkeypatch, service, drive)

    def run(on: date) -> None:
        drive.today = on
        drive.uploads.clear()
        assert ta.main(["--start-date", week.start_date.isoformat()] if on == TODAY else [], today=on) == 0

    monkeypatch.setenv("TELEMETRY_RAW_RETENTION_DAYS", "10")
    run(TODAY)
    # An offline client sends a Sunday event on Thursday; it lands under 13 Dec.
    keys.append("raw/2026/12/13/late.ndjson.gz")
    run(date(2026, 12, 18))
    assert len(raw_events(bundle_file(drive, week, ta.SESSION_FILE))) == 2
    run(date(2026, 12, 22))  # 13 Dec + 9: the week has settled, and this is its final archive
    assert ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) in drive.uploads
    run(date(2026, 12, 23))
    assert ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) not in drive.uploads


def test_a_failed_week_does_not_stop_the_others_and_is_retried_next_run(monkeypatch, env):
    weeks = ta.weeks_to_catch_up(TODAY, 21)
    service = FakeService({week_key(week): [f"raw/{week.start_date:%Y/%m/%d}/x.ndjson.gz"] for week in weeks})
    service.fail(f"start_date={weeks[0].start_date.isoformat()}", *[OSError("down")] * ta.REQUEST_ATTEMPTS)
    drive = FakeDrive()
    install(monkeypatch, service, drive)
    monkeypatch.setenv("TELEMETRY_RAW_RETENTION_DAYS", "21")

    assert ta.main([], today=TODAY) == 1
    assert ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, weeks[0]) not in drive.files
    assert ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, weeks[-1]) in drive.files

    drive.uploads.clear()
    assert ta.main([], today=TODAY) == 0
    assert drive.uploads[:2] == [
        f"{ta.DEFAULT_ARCHIVE_PREFIX}-{weeks[0].label}.tar.gz",
        ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, weeks[0]),
    ]


def test_paged_manifest_is_followed_to_the_end(monkeypatch, env):
    last = ta.previous_week_range(TODAY)
    keys = [f"raw/2026/12/07/{i:03}.ndjson.gz" for i in range(7)]
    service = FakeService({week_key(last): keys}, page_size=3)
    drive = FakeDrive()
    install(monkeypatch, service, drive)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 0
    assert bundle_members(drive, last) == [ta.SESSION_FILE]
    manifest = json.loads(drive.files[ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, last)])
    assert manifest["object_count"] == 1 and manifest["event_count"] == 7 and manifest["next_cursor"] is None
    assert [o["key"] for o in manifest["objects"]] == [ta.SESSION_FILE]
    assert sum("/v1/archive/manifest" in url for url in service.requests) == 3


def test_repeated_cursor_is_an_error_not_a_loop(monkeypatch, env):
    responses = iter(
        [
            {"objects": [{"key": "raw/a"}], "next_cursor": "raw/a"},
            {"objects": [], "next_cursor": "raw/a"},
        ]
    )
    monkeypatch.setattr(ta, "request_json", lambda *args: next(responses))
    with pytest.raises(RuntimeError, match="repeated cursor raw/a"):
        ta.fetch_manifest("https://x.invalid", "t", ta.previous_week_range(TODAY))


def test_client_errors_are_not_retried(monkeypatch, env):
    from urllib.error import HTTPError

    def unauthorized(request, timeout=None):
        raise HTTPError(request.full_url, 401, "Unauthorized", Message(), io.BytesIO(b'{"error":"bad token"}'))

    monkeypatch.setattr(ta, "urlopen", unauthorized)
    with pytest.raises(RuntimeError, match=r"Archive request failed \(401\)"):
        ta.request_json("https://x.invalid", "t", "/v1/archive/manifest", {})
    assert env == []


def test_daily_run_on_a_monday_archives_the_week_that_just_ended():
    # 03:30 on Monday in Europe is already Monday in UTC, so the week just ended is due.
    assert ta.weeks_to_catch_up(date(2026, 12, 14), 90)[-1] == ta.ArchiveRange(date(2026, 12, 7), date(2026, 12, 13))
    # East of UTC the run is still on Sunday in UTC; the week is picked up by Tuesday's run instead.
    assert ta.weeks_to_catch_up(date(2026, 12, 13), 90)[-1] == ta.ArchiveRange(date(2026, 11, 30), date(2026, 12, 6))


def test_dry_run_lists_weeks_and_writes_nothing(monkeypatch, env, capsys):
    weeks = ta.weeks_to_catch_up(TODAY, 90)
    done = {ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week) for week in weeks[:-2]}
    service = FakeService({week_key(weeks[-1]): ["raw/2026/12/07/a.ndjson.gz", "raw/2026/12/08/b.ndjson.gz"]})
    drive = FakeDrive(done)
    install(monkeypatch, service, drive)

    assert ta.main(["--dry-run"], today=TODAY) == 0
    out = capsys.readouterr().out
    assert f"Would archive {weeks[-2].label}: 0 object(s), 0 bytes" in out
    assert f"Would archive {weeks[-1].label}: 2 object(s), 2 bytes" in out
    assert drive.uploads == []
    assert not any("/v1/archive/object" in url for url in service.requests)


def test_failed_weeks_send_one_alert_naming_them(monkeypatch, env):
    weeks = ta.weeks_to_catch_up(TODAY, 21)
    monkeypatch.setenv("TELEMETRY_RAW_RETENTION_DAYS", "21")
    monkeypatch.setenv("TELEMETRY_ALERT_ACCOUNT", "ops@example.invalid")
    service = FakeService({week_key(week): [f"raw/{week.start_date:%Y/%m/%d}/x.ndjson.gz"] for week in weeks})
    service.fail(f"start_date={weeks[0].start_date.isoformat()}", *[OSError("down")] * ta.REQUEST_ATTEMPTS)
    drive = FakeDrive()
    gws = FakeGws()
    install(monkeypatch, service, drive)
    monkeypatch.setattr(ta.subprocess, "run", gws)

    assert ta.main([], today=TODAY) == 1
    assert len(gws.sent) == 1
    alert = gws.sent[0]
    assert alert["account"] == alert["to"] == "ops@example.invalid"
    assert alert["subject"] == f"GMS MCP telemetry archive: 1 of {len(weeks)} week(s) not archived"
    assert f"{weeks[0].label}: Archive request failed after 5 attempts: down" in alert["body"]


def test_a_clean_run_sends_no_alert(monkeypatch, env):
    monkeypatch.setenv("TELEMETRY_ALERT_ACCOUNT", "ops@example.invalid")
    last = ta.previous_week_range(TODAY)
    install(monkeypatch, FakeService({week_key(last): ["raw/2026/12/07/a.ndjson.gz"]}), FakeDrive())
    gws = FakeGws()
    monkeypatch.setattr(ta.subprocess, "run", gws)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 0
    assert gws.sent == []


def test_a_scheduled_run_that_crashes_alerts_but_a_manual_check_does_not(monkeypatch, env):
    monkeypatch.setenv("TELEMETRY_ALERT_ACCOUNT", "ops@example.invalid")
    monkeypatch.delenv("TELEMETRY_ARCHIVE_TOKEN")
    install(monkeypatch, FakeService({}), FakeDrive())
    gws = FakeGws()
    monkeypatch.setattr(ta.subprocess, "run", gws)

    with pytest.raises(RuntimeError, match="TELEMETRY_ARCHIVE_TOKEN"):
        ta._run([])
    assert [alert["subject"] for alert in gws.sent] == ["GMS MCP telemetry archive: run failed"]

    with pytest.raises(RuntimeError):
        ta._run(["--dry-run"])
    assert len(gws.sent) == 1


def test_restore_check_compares_the_bundle_with_its_manifest(monkeypatch, env, capsys):
    last = ta.previous_week_range(TODAY)
    keys = ["aggregates/2026/12/07.json", "raw/2026/12/07/a.ndjson.gz"]
    service = FakeService({week_key(last): keys})
    drive = FakeDrive()
    install(monkeypatch, service, drive)
    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 0

    manifest_file = ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, last)
    manifest = json.loads(drive.files[manifest_file])

    assert ta.main(["--check-restore"], today=TODAY) == 0
    assert f"Restore check {last.label}: all 2 object(s) restored with matching sizes." in capsys.readouterr().out

    manifest["objects"].append({"key": "raw/2026/12/08/missing.ndjson.gz", "size": 5})
    manifest["objects"][0]["size"] = 1
    drive.files[manifest_file] = json.dumps(manifest).encode()
    assert ta.main(["--check-restore", last.label], today=TODAY) == 1
    err = capsys.readouterr().err
    assert "raw/2026/12/08/missing.ndjson.gz is in the manifest but not in the bundle." in err
    assert "aggregates/2026/12/07.json restored with" in err


def test_restore_check_reports_a_missing_bundle(monkeypatch, env, capsys):
    last = ta.previous_week_range(TODAY)
    manifest = {"objects": [{"key": "raw/2026/12/07/a.ndjson.gz", "size": 3}]}
    drive = FakeDrive()
    drive.files[ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, last)] = json.dumps(manifest).encode()
    install(monkeypatch, FakeService({}), drive)

    assert ta.main(["--check-restore", last.label], today=TODAY) == 1
    assert "is missing but its manifest lists 1 object(s)" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "darwin", reason="install.sh writes a launchd job")
def test_install_unpacks_a_commit_and_points_current_at_it(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "launchctl.log"
    (fake_bin / "launchctl").write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    (fake_bin / "launchctl").chmod(0o755)
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    has_job = (
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{sha}:services/telemetry-archive/install.sh"]
        ).returncode
        == 0
    )
    if not has_job:
        pytest.skip("HEAD does not contain services/telemetry-archive yet")
    env = {**os.environ, "HOME": str(home), "PATH": f"{fake_bin}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["/bin/zsh", str(ARCHIVE_DIR / "install.sh")], capture_output=True, text=True, env=env, check=False
    )

    assert result.returncode == 0, result.stderr
    current = home / ".local" / "share" / "gms-mcp-telemetry-archive" / "current"
    assert os.readlink(current) == f"releases/{sha}"
    assert (current / "VERSION").read_text().strip() == sha
    assert (current / "run.sh").exists() and (current / "telemetry_archive.py").exists()
    plist = (home / "Library" / "LaunchAgents" / "com.ampersand.gms-mcp-telemetry-archive.plist").read_text()
    assert f"{current}/run.sh" in plist
    assert "<key>Weekday</key>" not in plist
    assert "bootstrap" in calls.read_text()


@pytest.mark.parametrize(
    "key",
    ["../escaped.txt", "raw/../../escaped.txt", "/etc/passwd", "raw\\..\\escaped.txt", "C:/escaped.txt", ""],
)
def test_object_keys_that_could_leave_the_download_folder_are_refused(tmp_path, key):
    root = tmp_path / "download"
    root.mkdir()
    with pytest.raises(RuntimeError, match="unsafe object key"):
        ta.safe_object_path(root, key)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["download"]


def test_ordinary_object_keys_stay_under_the_download_folder(tmp_path):
    path = ta.safe_object_path(tmp_path, "raw/2026/12/10/batch-abc.ndjson.gz")
    assert path == tmp_path / "raw" / "2026" / "12" / "10" / "batch-abc.ndjson.gz"


def test_a_redirect_is_refused_so_the_token_never_follows_it():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/v1/archive/manifest"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{server.server_port}/elsewhere")
                self.end_headers()
                return
            seen.append(self.headers.get("authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match=r"failed \(302\).*redirect to .* refused"):
            ta.request_json(f"http://127.0.0.1:{server.server_port}", "secret", "/v1/archive/manifest", {})
    finally:
        server.shutdown()
        server.server_close()
    assert seen == []


def bundle_file(drive: FakeDrive, week: Week, key: str) -> bytes:
    data = drive.files[f"{ta.DEFAULT_ARCHIVE_PREFIX}-{week.label}.tar.gz"]
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        member = archive.extractfile(key)
        assert member is not None
        return member.read()


def test_archived_events_have_only_bundle_local_identifiers(monkeypatch, env):
    last = ta.previous_week_range(TODAY)
    keys = ["aggregates/2026/12/07/summary.json", "raw/2026/12/07/a.ndjson.gz"]
    drive = FakeDrive()
    install(monkeypatch, FakeService({week_key(last): keys}), drive)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 0

    raw = bundle_file(drive, last, ta.SESSION_FILE)
    [event] = raw_events(raw)
    assert event.pop("event_id") != keys[1]
    assert event.pop("session_id") != "a" * 32
    assert event == {"tool_name": "gm_compile", "elapsed_ms": 0}
    assert bundle_file(drive, last, keys[0]) == f"data for {keys[0]}".encode()
    manifest = json.loads(drive.files[ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, last)])
    assert manifest["archive_version"] == 2 and manifest["session_count"] == 1
    assert keys[1] not in json.dumps(manifest)
    assert {item["key"]: item["size"] for item in manifest["objects"]}[ta.SESSION_FILE] == len(raw)


def test_a_raw_object_that_cannot_be_cleaned_stops_its_week_from_uploading(monkeypatch, env, capsys):
    last = ta.previous_week_range(TODAY)
    keys = ["raw/2026/12/07/a.ndjson.gz", "raw/2026/12/07/b.json"]
    drive = FakeDrive()
    install(monkeypatch, FakeService({week_key(last): keys}), drive)

    assert ta.main(["--start-date", last.start_date.isoformat()], today=TODAY) == 1
    assert drive.uploads == []
    assert "Refusing to archive raw/2026/12/07/b.json" in capsys.readouterr().err


def test_strip_archived_cleans_old_weeks_once_and_they_still_restore(monkeypatch, env, capsys):
    old = ta.ArchiveRange(date(2026, 4, 20), date(2026, 4, 26))
    empty = ta.ArchiveRange(date(2026, 4, 27), date(2026, 5, 3))
    prefix = ta.DEFAULT_ARCHIVE_PREFIX
    key = "raw/2026/04/21/a.ndjson.gz"
    original = raw_object(raw_event(key), dict(raw_event("e2"), session_id="c" * 32))

    drive = FakeDrive()
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode="w:gz") as archive:
        info = tarfile.TarInfo(key)
        info.size = len(original)
        archive.addfile(info, io.BytesIO(original))
    drive.files[f"{prefix}-{old.label}.tar.gz"] = bundle.getvalue()
    drive.files[ta.manifest_name(prefix, old)] = json.dumps({"objects": [{"key": key, "size": len(original)}]}).encode()
    drive.files[ta.manifest_name(prefix, empty)] = json.dumps({"objects": []}).encode()
    install(monkeypatch, FakeService({}), drive)

    # Simulate interruption between the two uploads, then recover the same mapping.
    old_manifest = drive.files[ta.manifest_name(prefix, old)]
    assert ta.main(["--strip-archived"], today=TODAY) == 0
    drive.files[ta.manifest_name(prefix, old)] = old_manifest
    drive.uploads.clear()
    assert ta.main(["--strip-archived"], today=TODAY) == 0
    assert drive.uploads == [ta.manifest_name(prefix, old)]
    events = raw_events(bundle_file(drive, old, ta.SESSION_FILE))
    assert len(events) == len({row["session_id"] for row in events}) == 2
    assert json.loads(drive.files[ta.manifest_name(prefix, empty)])["archive_version"] == 2
    assert ta.main(["--check-restore", old.label], today=TODAY) == 0

    drive.uploads.clear()
    capsys.readouterr()
    assert ta.main(["--strip-archived"], today=TODAY) == 0
    assert drive.uploads == []
    assert "Migrated 0 archived week(s); 2 already clean." in capsys.readouterr().out


def test_relative_times_span_files_and_midnight_and_ids_rotate(tmp_path):
    source = tmp_path / "source"
    (source / "raw").mkdir(parents=True)
    late = dict(raw_event("later"), timestamp="2026-04-22T00:00:00.150Z", duration_ms=12)
    early = dict(raw_event("first"), timestamp="2026-04-21T23:59:59.900Z")
    other = dict(raw_event("other"), session_id="another")
    keys = ["raw/a.ndjson.gz", "raw/b.ndjson.gz"]
    (source / keys[0]).write_bytes(raw_object(late, other))
    (source / keys[1]).write_bytes(raw_object(early, late))
    previous = set()
    for attempt in ("one", "two"):
        manifest = {"objects": [{"key": k, "uploaded_at": "private"} for k in keys]}
        output = tmp_path / attempt
        ta.prepare_archive(source, output, manifest)
        rows = raw_events((output / ta.SESSION_FILE).read_bytes())
        assert len(rows) == 4 and manifest["session_count"] == 2
        assert "private" not in json.dumps(manifest)
        assert all(not {"timestamp", "install_hash"} & row.keys() for row in rows)
        later = [r for r in rows if r.get("duration_ms") == 12]
        assert len(later) == 2 and later[0] == later[1]
        assert [r["elapsed_ms"] for r in rows if r["session_id"] == later[0]["session_id"]] == [0, 250, 250]
        ids = {row[key] for row in rows for key in ("session_id", "event_id")}
        assert len(ids) == 5 and not ids & previous
        previous = ids


@pytest.mark.parametrize("changes", [{"timestamp": "bad"}, {"session_id": None}, {"new_field": "private"}])
def test_unrecoverable_or_unknown_data_is_not_archived(changes):
    with pytest.raises((RuntimeError, ValueError)):
        ta.archive_events([dict(raw_event("one"), **changes)])


def test_migration_refuses_missing_bundle(monkeypatch, env):
    drive = FakeDrive()
    name = ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, ta.previous_week_range(TODAY))
    drive.files[name] = json.dumps({"objects": [{"key": "raw/a.ndjson.gz", "size": 50}]}).encode()
    install(monkeypatch, FakeService({}), drive)
    assert ta.main(["--strip-archived"], today=TODAY) == 1
    assert drive.uploads == []


def test_migration_keeps_original_export_time_for_late_arrivals(monkeypatch, env):
    week = ta.ArchiveRange(date(2026, 11, 30), date(2026, 12, 6))
    name = ta.manifest_name(ta.DEFAULT_ARCHIVE_PREFIX, week)
    drive = FakeDrive()
    drive.files[name] = b'{"objects":[]}'
    drive.uploaded_on[name] = date(2026, 12, 7)
    install(monkeypatch, FakeService({}), drive)
    upload = ta.upload_to_drive

    def check_time(binary, remote, folder, path):
        exported = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date()
        assert exported == date(2026, 12, 7)
        assert not ta.is_settled(week, exported)
        upload(binary, remote, folder, path)

    monkeypatch.setattr(ta, "upload_to_drive", check_time)
    assert ta.main(["--strip-archived"], today=date(2026, 12, 17)) == 0
    assert drive.uploads == [name]
