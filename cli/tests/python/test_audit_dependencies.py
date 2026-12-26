from __future__ import annotations

from pathlib import Path

import pytest

from scripts.audit_dependencies import ACCEPTED, AcceptedAdvisory, find_problems, source_mentions

ENTRY = AcceptedAdvisory("GHSA-known", "pillow", "13.0.0", "ImageMath", "not reachable")


def _vulnerability(advisory_id="CVE-known", aliases=("GHSA-known",), fixed=()):
    return {"id": advisory_id, "aliases": list(aliases), "fix_versions": list(fixed)}


def _problems(vulnerabilities, *, name="pillow", version="13.0.0", affecting=("GHSA-known",), mentions=()):
    report = {"dependencies": [{"name": name, "version": version, "vulns": vulnerabilities}]}
    return find_problems(
        report, [ENTRY], lambda _package: ("13.0.1", set(affecting)), lambda _word: [Path(p) for p in mentions]
    )


def test_the_accepted_advisory_passes_while_no_release_fixes_it():
    assert _problems([_vulnerability()]) == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ({"vulnerabilities": [_vulnerability(), _vulnerability("CVE-new", ())]}, "CVE-new"),
        ({"vulnerabilities": [_vulnerability(fixed=["13.0.1"])]}, "is fixed in 13.0.1"),
        ({"vulnerabilities": [_vulnerability()], "affecting": ()}, "13.0.1 is not affected"),
        ({"vulnerabilities": []}, "no longer matches the lock"),
        ({"vulnerabilities": [_vulnerability()], "version": "13.0.1"}, "pillow 13.0.1: CVE-known"),
        ({"vulnerabilities": [_vulnerability()], "name": "other"}, "other 13.0.0: CVE-known"),
        ({"vulnerabilities": [_vulnerability()], "mentions": ["src/a.py"]}, "a.py mentions ImageMath"),
    ],
)
def test_everything_else_fails(case, expected):
    assert any(expected in problem for problem in _problems(**case))


def test_a_dependency_that_was_not_audited_fails():
    report = {"dependencies": [{"name": "left-out", "skip_reason": "not on PyPI"}]}
    assert find_problems(report, []) == ["left-out was not audited: not on PyPI"]


def test_our_code_does_not_reach_an_accepted_advisory():
    for entry in ACCEPTED:
        assert source_mentions(entry.unreachable_while_unused) == []
