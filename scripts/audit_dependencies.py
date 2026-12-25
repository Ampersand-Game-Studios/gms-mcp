#!/usr/bin/env python3
"""Audit every locked dependency, allowing only the advisories accepted below.

Reads the exported requirements on standard input and fails on any known vulnerability.
An accepted advisory stops being accepted, and fails the audit again, as soon as
- the advisory names a fixed version, or the package's newest release is not affected by it,
- the advisory no longer matches the locked version, so the entry is out of date, or
- our own code mentions the module that makes the advisory reachable.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class AcceptedAdvisory:
    advisory_id: str
    package: str
    version: str
    unreachable_while_unused: str
    reason: str


ACCEPTED: tuple[AcceptedAdvisory, ...] = (
    AcceptedAdvisory(
        advisory_id="GHSA-rr9w-vmjp-9cg9",  # CVE-2026-137940
        package="pillow",
        version="13.0.0",
        unreachable_while_unused="ImageMath",
        reason=(
            "Pillow's ImageMath divide and modulo can crash the process on a crafted 32-bit image. "
            "Every Pillow release is affected. gms-mcp opens only PNG files for sprite imports and never uses "
            "ImageMath, and no other Pillow module uses it either."
        ),
    ),
)


def advisories_for_newest_release(package: str) -> tuple[str, set[str]]:
    """Return the newest release on PyPI and every advisory ID and alias that still affects it."""
    with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=30) as response:
        data = json.load(response)
    ids: set[str] = set()
    for entry in data["vulnerabilities"]:
        if not entry.get("withdrawn"):
            ids.update([entry["id"], *entry.get("aliases", [])])
    return data["info"]["version"], ids


def source_mentions(word: str, source_root: Path = REPO_ROOT / "src") -> list[Path]:
    return [path for path in sorted(source_root.rglob("*.py")) if word in path.read_text(encoding="utf-8")]


def find_problems(
    report: dict[str, Any],
    accepted: Sequence[AcceptedAdvisory] = ACCEPTED,
    newest_release: Callable[[str], tuple[str, set[str]]] = advisories_for_newest_release,
    mentions: Callable[[str], list[Path]] = source_mentions,
) -> list[str]:
    """Return every reason the audit must fail; an empty list means it passes."""
    problems: list[str] = []
    matched: set[str] = set()
    for dependency in report["dependencies"]:
        name = dependency["name"]
        if "skip_reason" in dependency:
            problems.append(f"{name} was not audited: {dependency['skip_reason']}")
            continue
        for vulnerability in dependency["vulns"]:
            ids = {vulnerability["id"], *vulnerability["aliases"]}
            found = f"{name} {dependency['version']}: {vulnerability['id']}"
            entry = next(
                (
                    item
                    for item in accepted
                    if item.advisory_id in ids and (item.package, item.version) == (name.lower(), dependency["version"])
                ),
                None,
            )
            fixed = ", ".join(vulnerability["fix_versions"])
            if entry is None:
                problems.append(f"{found} (fixed in: {fixed or 'no release yet'})")
                continue
            matched.add(entry.advisory_id)
            if fixed:
                problems.append(f"{found} is fixed in {fixed}. Upgrade and remove its entry from ACCEPTED.")
    for entry in accepted:
        if entry.advisory_id not in matched:
            problems.append(f"{entry.advisory_id} no longer matches the lock. Remove its entry from ACCEPTED.")
            continue
        version, affecting = newest_release(entry.package)
        if entry.advisory_id not in affecting:
            problems.append(
                f"{entry.package} {version} is not affected by {entry.advisory_id}. "
                "Upgrade and remove its entry from ACCEPTED."
            )
        for path in mentions(entry.unreachable_while_unused):
            problems.append(f"{path} mentions {entry.unreachable_while_unused}, which {entry.advisory_id} can crash.")
    return problems


def main() -> int:
    audit = subprocess.run(
        [sys.executable, "-m", "pip_audit", "--requirement", "/dev/stdin", "--no-deps", "--disable-pip", "--strict"]
        + ["--progress-spinner", "off", "--format", "json", "--desc", "off"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        report = json.loads(audit.stdout)
    except json.JSONDecodeError:
        print(f"pip-audit gave no report (exit code {audit.returncode}).", file=sys.stderr)
        return 1
    found = [vulnerability for item in report["dependencies"] for vulnerability in item.get("vulns", [])]
    # pip-audit exits 1 when it finds something; any other failure must not pass.
    if not report["dependencies"] or audit.returncode != (1 if found else 0):
        print(f"pip-audit did not finish cleanly (exit code {audit.returncode}).", file=sys.stderr)
        return 1
    problems = find_problems(report)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        return 1
    for entry in ACCEPTED:
        print(f"Accepted {entry.advisory_id} in {entry.package} {entry.version}: {entry.reason}")
    print(f"Audited {len(report['dependencies'])} locked dependencies.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
