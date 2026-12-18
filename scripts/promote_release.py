#!/usr/bin/env python3
"""Promote verified gms-mcp commits rapidly through dev -> pre-release -> main."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any, Sequence


def _run(cmd: list[str], *, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=capture, text=True, check=check)


def _gh_json(args: list[str]) -> Any:
    return json.loads(_run(["gh", *args]).stdout)


def _git_output(*args: str) -> str:
    return _run(["git", *args]).stdout.strip()


def _wait_for_branch_workflow(
    workflow: str, branch: str, sha: str, *, poll_seconds: int = 8, timeout_s: int = 900
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        runs = _gh_json(
            [
                "run",
                "list",
                "--workflow",
                workflow,
                "--event",
                "push",
                "--branch",
                branch,
                "--limit",
                "10",
                "--json",
                "databaseId,headSha,status,conclusion,url",
            ]
        )
        match = next((r for r in runs if r.get("headSha") == sha), None)
        if match and match.get("status") == "completed":
            if match.get("conclusion") != "success":
                raise RuntimeError(
                    f"{workflow} on {branch} ({sha[:7]}) finished with {match.get('conclusion')}: {match.get('url')}"
                )
            print(f"[OK] {workflow} on {branch} ({sha[:7]}) succeeded: {match.get('url')}")
            return match
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {workflow} on {branch} ({sha[:7]})")
        time.sleep(poll_seconds)


def _wait_for_pr_ci(pr_number: int, *, poll_seconds: int = 5, timeout_s: int = 900) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        view = _gh_json(["pr", "view", str(pr_number), "--json", "mergeStateStatus,statusCheckRollup"])
        rollup = view.get("statusCheckRollup") or []
        ci_checks = [c for c in rollup if c.get("name") == "ci"]
        if ci_checks:
            latest = ci_checks[-1]
            if latest.get("status") == "COMPLETED":
                if latest.get("conclusion") != "SUCCESS":
                    raise RuntimeError(f"PR #{pr_number} ci check failed: {latest.get('conclusion')}")
                if view.get("mergeStateStatus") == "CLEAN":
                    print(f"[OK] PR #{pr_number} ci passed and merge state is CLEAN.")
                    return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for PR #{pr_number} ci check")
        time.sleep(poll_seconds)


def _promote_step(source_branch: str, target_branch: str, *, dry_run: bool) -> str:
    _run(["git", "fetch", "origin", source_branch, target_branch])
    source_sha = _git_output("rev-parse", f"origin/{source_branch}")
    source_tree = _git_output("rev-parse", f"origin/{source_branch}^{{tree}}")
    target_tree = _git_output("rev-parse", f"origin/{target_branch}^{{tree}}")

    if source_tree == target_tree:
        print(f"[SKIP] origin/{target_branch} already has identical tree to origin/{source_branch} ({source_sha[:7]}).")
        return _git_output("rev-parse", f"origin/{target_branch}")

    print(f"[STEP] Verifying {source_branch} ({source_sha[:7]}) push CI passed...")
    _wait_for_branch_workflow("ci.yml", source_branch, source_sha)

    promo_branch = f"promote/{source_branch}-to-{target_branch}-{source_sha[:8]}"
    title = f"Promote {source_branch} to {target_branch} ({source_sha[:7]})"
    body = (
        f"Automated verified-tree promotion of `{source_branch}` (`{source_sha}`, tree `{source_tree}`) "
        f"to `{target_branch}`."
    )

    if dry_run:
        print(
            f"[DRY-RUN] Would create {promo_branch}, merge origin/{source_branch} into origin/{target_branch}, open PR, and merge."
        )
        return source_sha

    original_branch = _git_output("rev-parse", "--abbrev-ref", "HEAD")
    try:
        _run(["git", "checkout", "-B", promo_branch, f"origin/{target_branch}"])
        _run(
            [
                "git",
                "merge",
                "--no-ff",
                f"origin/{source_branch}",
                "-m",
                f"Merge {source_branch} into {target_branch} ({source_sha[:7]})",
            ]
        )
        _run(["git", "push", "-u", "origin", promo_branch, "--force-with-lease"])
    finally:
        _run(["git", "checkout", original_branch], check=False)
        _run(["git", "branch", "-D", promo_branch], check=False)

    pr_url = _run(
        [
            "gh",
            "pr",
            "create",
            "--base",
            target_branch,
            "--head",
            promo_branch,
            "--title",
            title,
            "--body",
            body,
        ]
    ).stdout.strip()
    pr_number = int(pr_url.rstrip("/").split("/")[-1])
    print(f"[PR] Opened {pr_url}")

    _wait_for_pr_ci(pr_number)
    _run(["gh", "pr", "merge", str(pr_number), "--merge", "--delete-branch"])
    _run(["git", "fetch", "origin", target_branch])
    merged_sha = _git_output("rev-parse", f"origin/{target_branch}")
    print(f"[MERGED] {target_branch} is now {merged_sha[:7]}")

    _wait_for_branch_workflow("ci.yml", target_branch, merged_sha)
    _wait_for_branch_workflow("publish.yml", target_branch, merged_sha)
    return merged_sha


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to", choices=("pre-release", "main"), default="main", help="Final branch to promote to")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify upstream CI and print planned promotion steps without mutating git/GitHub",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if _git_output("status", "--porcelain"):
        print("[ERROR] Working tree has uncommitted changes; commit or stash before promoting.", file=sys.stderr)
        return 1

    _promote_step("dev", "pre-release", dry_run=args.dry_run)
    if args.to == "main":
        _promote_step("pre-release", "main", dry_run=args.dry_run)
    print("[DONE] Promotion complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
