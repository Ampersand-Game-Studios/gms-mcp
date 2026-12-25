"""The kept worker answers reads as a disposable one does, and is never needed for an answer."""

import argparse
import json
import os
import threading
import time
from pathlib import Path

import pytest

from gms_mcp.server import direct, direct_reader
from gms_mcp.server.direct_reader import READ_ONLY_HANDLERS, DirectReader, only_reads


def read_probe(args):
    """Runs in the worker: says which process answered, and where."""
    print("printed")
    if getattr(args, "noise", False):
        os.write(1, b"not an answer\n")
    if getattr(args, "started", None):
        Path(args.started).write_text("started", encoding="utf-8")
    time.sleep(getattr(args, "sleep", 0))
    if getattr(args, "die", False):
        # Only the first process that is asked dies.
        try:
            Path(args.die).unlink()
        except FileNotFoundError:
            pass
        else:
            os._exit(3)
    if getattr(args, "fail", False):
        raise RuntimeError("broken read")
    return {"ok": True, "pid": os.getpid(), "cwd": os.getcwd(), "text": getattr(args, "text", None)}


@pytest.fixture
def project(tmp_path):
    (tmp_path / "game.yyp").write_text('{"resources": []}', encoding="utf-8")
    return tmp_path.resolve()


@pytest.fixture
def reader(monkeypatch):
    kept = DirectReader()
    monkeypatch.setattr(direct, "READER", kept)
    monkeypatch.setattr(direct_reader, "READ_ONLY_HANDLERS", {(read_probe.__module__, "read_probe")})
    yield kept
    kept.close()


def ask(project, timeout=30, **args):
    return direct._run_direct(read_probe, argparse.Namespace(**args), str(project), timeout, normalize_result=False)


def test_one_process_answers_every_read(project, reader):
    first, second = ask(project, text="é\u2028\n", noise=True), ask(project)
    assert first.ok and second.ok
    # A Windows virtual environment starts Python through a launcher, which has an id of its own.
    assert first.pid == second.pid
    assert first.result["pid"] == second.result["pid"] != os.getpid()
    assert Path(first.result["cwd"]) == project
    assert first.result["text"] == "é\u2028\n"
    assert first.stdout.splitlines()[-1] == "printed"


def test_a_failed_read_is_reported_and_the_process_stays(project, reader):
    failed = ask(project, fail=True)
    assert not failed.ok and "broken read" in (failed.error or "")
    assert ask(project).pid == failed.pid


def test_a_process_that_dies_is_replaced_by_a_disposable_worker(project, reader, tmp_path):
    pid = ask(project).result["pid"]
    marker = tmp_path / "die"
    marker.write_text("", encoding="utf-8")
    answer = ask(project, die=str(marker))
    assert answer.ok and answer.result["pid"] != pid
    assert ask(project).result["pid"] not in {pid, answer.result["pid"]}


def test_a_changed_environment_starts_another_process(project, reader, monkeypatch):
    pid = ask(project).result["pid"]
    monkeypatch.setenv("GMS_MCP_READER_TEST", "1")
    assert ask(project).result["pid"] != pid


def test_a_timeout_stops_the_process(project, reader):
    kept = ask(project).pid
    late = ask(project, timeout=1, sleep=30)
    assert late.timed_out and not late.ok and late.pid == kept
    assert reader._process is None
    assert ask(project).ok


def test_a_read_does_not_wait_for_another(project, reader, tmp_path):
    ask(project)
    started = tmp_path / "started"
    answers = {}
    slow = threading.Thread(target=lambda: answers.update(slow=ask(project, sleep=3, started=str(started))))
    slow.start()
    while not started.exists():
        time.sleep(0.01)
    quick = ask(project)
    assert "slow" not in answers
    slow.join()
    assert quick.ok and answers["slow"].ok and quick.result["pid"] != answers["slow"].result["pid"]


def test_kept_process_sees_every_change_to_the_project(project):
    from gms_helpers.commands.maintenance_commands import handle_maintenance_validate_json

    def report():
        return direct._run_direct(
            handle_maintenance_validate_json, argparse.Namespace(), str(project), 30, normalize_result=False
        ).result

    before = report()
    asset = project / "notes/n_1/n_1.yy"
    asset.parent.mkdir(parents=True)
    asset.write_text("{", encoding="utf-8")
    broken = report()
    asset.write_text("{}", encoding="utf-8")
    fixed = report()
    asset.unlink()
    assert json.dumps(broken) != json.dumps(fixed)
    assert "n_1.yy" in json.dumps(broken)
    assert report() == before


def test_kept_handlers_exist_and_are_kept_for_reading_only():
    import importlib

    for module, name in READ_ONLY_HANDLERS:
        assert callable(getattr(importlib.import_module(module), name))
        assert only_reads(module, name, argparse.Namespace())
    lint = ("gms_helpers.commands.maintenance_commands", "handle_maintenance_lint")
    assert not only_reads(*lint, argparse.Namespace(fix=True))
    assert not only_reads("gms_helpers.commands.maintenance_commands", "handle_maintenance_auto", argparse.Namespace())
