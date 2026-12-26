"""The kept worker answers reads as a disposable one does, and is never needed for an answer."""

import argparse
import json
import os
import threading
import time
from pathlib import Path

import pytest

from gms_mcp.server import direct
from gms_mcp.server.kept_worker import KeptWorker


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
    return {
        "ok": True,
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "text": getattr(args, "text", None),
        "environment": list(os.environ) if getattr(args, "environment", False) else None,
    }


@pytest.fixture
def project(tmp_path):
    (tmp_path / "game.yyp").write_text('{"resources": []}', encoding="utf-8")
    return tmp_path.resolve()


@pytest.fixture
def reader(monkeypatch):
    kept = KeptWorker()
    monkeypatch.setattr(direct, "WORKER", kept)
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


def test_a_change_is_never_run_twice(project, reader, tmp_path):
    from gms_helpers.transactions import GameMakerProjectTransaction

    ask(project)
    marker = tmp_path / "die"
    marker.write_text("", encoding="utf-8")
    transaction = GameMakerProjectTransaction(project, "probe")
    transaction.begin()
    try:
        answer = ask(project, die=str(marker))
        assert not answer.ok and "exited without a response" in (answer.error or "")
        assert not marker.exists()
        again = ask(project, environment=True)
        assert again.ok and "GMS_MCP_TRANSACTION_ROOT" in again.result["environment"]
    finally:
        transaction.rollback()
        transaction.cleanup()
    after = ask(project, environment=True)
    assert after.pid == again.pid
    assert "GMS_MCP_TRANSACTION_ROOT" not in after.result["environment"]


def test_a_process_that_left_before_taking_the_call_is_replaced(project, reader):
    ask(project)
    reader._process.kill()
    reader._process.wait()
    assert ask(project).ok
