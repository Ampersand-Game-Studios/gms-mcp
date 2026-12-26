#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


try:
    from packaging.version import InvalidVersion, Version
except ModuleNotFoundError as e:  # pragma: no cover
    raise SystemExit("Missing dependency: packaging (pip install packaging)") from e


PROJECT_NAME = "gms-mcp"
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


@dataclass(frozen=True)
class Computed:
    version: str
    should_publish: bool
    reason: str


def _github_output_set(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{key}={value}\n")


def _fetch_pypi_versions(project: str) -> list[str]:
    url = f"https://pypi.org/pypi/{project}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return list((payload.get("releases") or {}).keys())


def _parse_versions(version_strings: list[str]) -> list[Version]:
    parsed: list[Version] = []
    for s in version_strings:
        try:
            parsed.append(Version(s))
        except InvalidVersion:
            continue
    return parsed


def _latest_final_base(existing: list[Version]) -> Version:
    finals = [v for v in existing if not v.is_prerelease and not v.is_devrelease]
    if not finals:
        return Version("0.0.0")
    latest = max(finals)
    return Version(latest.base_version)


def _bump_patch(base: Version) -> Version:
    release = list(base.release)
    while len(release) < 3:
        release.append(0)
    major, minor, patch = release[0], release[1], release[2]
    return Version(f"{major}.{minor}.{patch + 1}")


def _release_floor(pyproject: Path = PYPROJECT) -> Version:
    """Lowest final version the next release may take, from ``[tool.gms-mcp] release-floor``.

    Raising it starts a new minor or major line; once that final is on PyPI, patches resume above it.
    """
    with pyproject.open("rb") as f:
        raw = tomllib.load(f).get("tool", {}).get("gms-mcp", {}).get("release-floor")
    if raw is None:
        return Version("0.0.0")
    try:
        floor = Version(str(raw))
    except InvalidVersion as e:
        raise SystemExit(f"Invalid release-floor in {pyproject.name}: {raw!r}") from e
    if floor.is_prerelease or floor.is_devrelease or floor.is_postrelease or floor.local or len(floor.release) != 3:
        raise SystemExit(f"release-floor must be a plain MAJOR.MINOR.PATCH version, got {raw!r}")
    return floor


def _run_ordinal() -> int:
    run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or "0")
    run_attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT") or "1")
    return run_number * 100 + (run_attempt - 1)


def _compute_candidate(*, ref_name: str) -> Computed:
    existing_strings = _fetch_pypi_versions(PROJECT_NAME)
    existing_versions = set(_parse_versions(existing_strings))

    if ref_name not in {"dev", "pre-release", "main"}:
        raise SystemExit(f"Unsupported release branch: {ref_name!r}")

    base = _latest_final_base(list(existing_versions))
    next_base = max(_bump_patch(base), _release_floor())
    ordinal = _run_ordinal()

    if ref_name == "main":
        candidate = Version(str(next_base))
    elif ref_name == "dev":
        candidate = Version(f"{next_base}.dev{ordinal}")
    else:  # pre-release
        candidate = Version(f"{next_base}rc{ordinal}")

    if candidate in existing_versions:
        return Computed(version=str(candidate), should_publish=False, reason="version already on PyPI")

    return Computed(version=str(candidate), should_publish=True, reason=f"branch={ref_name}")


def main() -> int:
    ref_name = os.environ.get("RELEASE_REF_NAME") or os.environ.get("GITHUB_REF_NAME") or ""

    computed = _compute_candidate(ref_name=ref_name)

    _github_output_set("version", computed.version)
    _github_output_set("should_publish", "true" if computed.should_publish else "false")
    _github_output_set("reason", computed.reason)

    print(f"version={computed.version}")
    print(f"should_publish={'true' if computed.should_publish else 'false'}")
    print(f"reason={computed.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
