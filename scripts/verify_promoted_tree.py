#!/usr/bin/env python3
"""Fail-closed verifier for verified-tree promotion fast-paths in CI.

A promotion to `pre-release` or `main` may reuse an already-passing upstream push CI
run (including its real GameMaker certification) ONLY when:
1. The target branch is `pre-release` (upstream: `dev`) or `main` (upstream: `pre-release`, `dev`).
2. An authorized `push` run of `ci.yml` on that upstream branch concluded `success`.
3. The upstream run's commit has the EXACT same 40-hex Git tree SHA (`HEAD^{tree}`)
   as the commit under test (verified via GitHub's Git Data API).
4. When `--require-certification` is set (push events / publishing), that upstream run's
   downloaded `real-gamemaker-smoke-*` artifacts pass `verify_release_certification.verify_reports`
   for every required host/fixture against BOTH the upstream revision AND exact `head_tree`.

Any error, mismatch, or missing prerequisite fails closed (`verified=false`) so CI runs
the full suite from scratch.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import string
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Sequence

from scripts.verify_release_certification import REQUIRED_CERTIFICATIONS, verify_reports

ALLOWED_UPSTREAM_BRANCHES: dict[str, tuple[str, ...]] = {
    "pre-release": ("dev",),
    "main": ("pre-release", "dev"),
}
ORIGIN_FILENAME = "certification_origin.json"


def _is_full_sha(value: str) -> bool:
    return len(value) == 40 and all(ch in string.hexdigits for ch in value)


def _github_output_set(values: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8", newline="\n") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise ValueError(f"Unsafe GITHUB_OUTPUT value for {key}")
            handle.write(f"{key}={value}\n")


def _gh_json(args: list[str]) -> Any:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def _list_successful_push_runs(repo: str, branch: str, limit: int = 12) -> list[dict[str, Any]]:
    payload = _gh_json(
        [
            "api",
            f"repos/{repo}/actions/workflows/ci.yml/runs?branch={branch}&event=push&status=completed&per_page={limit}",
        ]
    )
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list):
        return []
    return [
        run
        for run in runs
        if isinstance(run, dict) and run.get("conclusion") == "success" and run.get("head_branch") == branch
    ]


def _commit_tree_sha(repo: str, commit_sha: str) -> str:
    payload = _gh_json(["api", f"repos/{repo}/git/commits/{commit_sha}"])
    tree = payload.get("tree") if isinstance(payload, dict) else None
    sha = str(tree.get("sha") or "").strip() if isinstance(tree, dict) else ""
    return sha


def _download_smoke_artifacts(repo: str, run_id: int, destination: Path) -> bool:
    destination.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "gh",
            "run",
            "download",
            str(run_id),
            "-R",
            repo,
            "--pattern",
            "real-gamemaker-smoke-*",
            "--dir",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def find_verified_upstream(
    *,
    repo: str,
    target_branch: str,
    head_tree: str,
    require_certification: bool,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Return verification result dict. Always fails closed (`verified: False`)."""
    upstream_branches = ALLOWED_UPSTREAM_BRANCHES.get(target_branch)
    if not upstream_branches:
        return {"verified": False, "reason": f"branch {target_branch!r} is not a promotion target"}
    if not _is_full_sha(head_tree):
        return {"verified": False, "reason": "invalid head tree SHA"}

    for upstream_branch in upstream_branches:
        try:
            runs = _list_successful_push_runs(repo, upstream_branch)
        except Exception as exc:
            return {"verified": False, "reason": f"failed to query upstream runs on {upstream_branch}: {exc}"}

        for run in runs:
            candidate_sha = str(run.get("head_sha") or "").strip()
            run_id = run.get("id")
            if not _is_full_sha(candidate_sha) or not isinstance(run_id, int):
                continue
            try:
                candidate_tree = _commit_tree_sha(repo, candidate_sha)
            except Exception:
                continue
            if candidate_tree != head_tree:
                continue

            if not require_certification:
                return {
                    "verified": True,
                    "certified_revision": candidate_sha,
                    "certified_tree": head_tree,
                    "upstream_run_id": run_id,
                    "upstream_branch": upstream_branch,
                    "reason": f"tree matches passing {upstream_branch} push CI run {run_id}",
                }

            with tempfile.TemporaryDirectory(prefix="gms-promoted-cert-") as temp_dir:
                staging_dir = Path(temp_dir) / "artifacts"
                if not _download_smoke_artifacts(repo, run_id, staging_dir):
                    continue
                if any(staging_dir.rglob(ORIGIN_FILENAME)):
                    # Always trace back to the original direct real-GameMaker run rather than chaining promoted bundles.
                    continue
                errors = verify_reports(
                    staging_dir,
                    list(REQUIRED_CERTIFICATIONS),
                    expected_revision=candidate_sha,
                    expected_tree=head_tree,
                )
                if errors:
                    continue

                if output_dir is not None:
                    if output_dir.exists():
                        shutil.rmtree(output_dir)
                    output_dir.mkdir(parents=True, exist_ok=True)
                    for report in sorted(staging_dir.rglob("real_gamemaker_smoke-*.json")):
                        shutil.copy2(report, output_dir / report.name)
                    origin = {
                        "certified_revision": candidate_sha,
                        "certified_tree": head_tree,
                        "upstream_run_id": run_id,
                        "upstream_branch": upstream_branch,
                    }
                    (output_dir / ORIGIN_FILENAME).write_text(json.dumps(origin, indent=2) + "\n", encoding="utf-8")

                return {
                    "verified": True,
                    "certified_revision": candidate_sha,
                    "certified_tree": head_tree,
                    "upstream_run_id": run_id,
                    "upstream_branch": upstream_branch,
                    "reason": f"tree and all {len(REQUIRED_CERTIFICATIONS)} GameMaker certifications match {upstream_branch} run {run_id}",
                }

    return {"verified": False, "reason": "no passing upstream push CI run matched this exact tree"}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repo slug")
    parser.add_argument("--target-branch", required=True, help="Branch being targeted (e.g. pre-release, main)")
    parser.add_argument("--head-tree", required=True, help="40-hex Git tree SHA of the commit under test")
    parser.add_argument(
        "--require-certification",
        action="store_true",
        help="Also download and verify all 6 real GameMaker certification reports from the upstream run",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional directory to copy verified certification reports and certification_origin.json into",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    result = find_verified_upstream(
        repo=args.repo,
        target_branch=args.target_branch,
        head_tree=args.head_tree,
        require_certification=args.require_certification,
        output_dir=args.output_dir,
    )
    verified = bool(result.get("verified"))
    _github_output_set(
        {
            "verified": "true" if verified else "false",
            "certified_revision": str(result.get("certified_revision") or ""),
            "upstream_run_id": str(result.get("upstream_run_id") or ""),
            "upstream_branch": str(result.get("upstream_branch") or ""),
            "reason": str(result.get("reason") or ""),
        }
    )
    print(f"[{'OK' if verified else 'MISS'}] {result.get('reason', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
