from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.generate_quality_reports as quality_reports
import scripts.select_test_shard as select_shard
import scripts.setup_gamemaker_ci as setup_ci
import scripts.verify_promoted_tree as verify_promoted
from scripts.verify_release_certification import REQUIRED_CERTIFICATIONS, verify_reports
from test_release_certification import _report

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestSelectTestShard(unittest.TestCase):
    def test_shards_partition_all_test_files_disjointly_and_exclude_standalone_gate(self):
        tests_dir = REPO_ROOT / "cli" / "tests" / "python"
        expected = {
            path.name
            for path in tests_dir.glob("test_*.py")
            if path.is_file() and path.name not in select_shard.EXCLUDED_FILES
        }
        shard1 = {path.name for path in select_shard.select_shard(tests_dir, 1, 2)}
        shard2 = {path.name for path in select_shard.select_shard(tests_dir, 2, 2)}

        self.assertTrue(shard1)
        self.assertTrue(shard2)
        self.assertEqual(shard1 & shard2, set())
        self.assertEqual(shard1 | shard2, expected)
        self.assertNotIn("test_final_verification.py", shard1 | shard2)

    def test_invalid_shard_arguments_raise(self):
        tests_dir = REPO_ROOT / "cli" / "tests" / "python"
        with self.assertRaises(ValueError):
            select_shard.select_shard(tests_dir, 0, 2)
        with self.assertRaises(ValueError):
            select_shard.select_shard(tests_dir, 3, 2)
        with self.assertRaises(ValueError):
            select_shard.select_shard(tests_dir, 1, 0)


class TestVerifyReleaseTreeAndPromotion(unittest.TestCase):
    def test_verify_reports_enforces_exact_source_tree_and_clean_checkout(self):
        tree_sha = "1" * 40
        rev_sha = "2" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024", host_platform="macos")
            payload["fixture"].update(source_revision=rev_sha, source_tree=tree_sha, source_dirty=False)
            (root / "real_gamemaker_smoke-macos-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            self.assertEqual(
                verify_reports(root, ["macos-gm-2024"], expected_revision=rev_sha, expected_tree=tree_sha),
                [],
            )
            mismatch = verify_reports(root, ["macos-gm-2024"], expected_revision=rev_sha, expected_tree="3" * 40)
            self.assertTrue(any("different source tree" in err for err in mismatch))

    def test_verify_promoted_tree_refuses_dev_and_non_matching_trees(self):
        result = verify_promoted.find_verified_upstream(
            repo="Ampersand-Game-Studios/gms-mcp",
            target_branch="dev",
            head_tree="a" * 40,
            require_certification=False,
        )
        self.assertFalse(result["verified"])

    def test_verify_promoted_tree_skips_chained_origin_and_verifies_direct_run(self):
        tree_sha = "a" * 40
        pre_sha = "b" * 40
        dev_sha = "c" * 40

        def fake_list(repo: str, branch: str, limit: int = 12):
            if branch == "pre-release":
                return [{"id": 1001, "head_sha": pre_sha, "head_branch": "pre-release", "conclusion": "success"}]
            if branch == "dev":
                return [{"id": 1000, "head_sha": dev_sha, "head_branch": "dev", "conclusion": "success"}]
            return []

        def fake_download(repo: str, run_id: int, destination: Path) -> bool:
            destination.mkdir(parents=True, exist_ok=True)
            if run_id == 1001:
                (destination / verify_promoted.ORIGIN_FILENAME).write_text("{}", encoding="utf-8")
                return True
            for cert_id in REQUIRED_CERTIFICATIONS:
                host, fixture = cert_id.split("-", 1)
                report = _report(fixture, host_platform=host)
                report["fixture"].update(source_revision=dev_sha, source_tree=tree_sha, source_dirty=False)
                (destination / f"real_gamemaker_smoke-{cert_id}.json").write_text(json.dumps(report), encoding="utf-8")
            return True

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "certified"
            with (
                mock.patch.object(verify_promoted, "_list_successful_push_runs", side_effect=fake_list),
                mock.patch.object(verify_promoted, "_commit_tree_sha", return_value=tree_sha),
                mock.patch.object(verify_promoted, "_download_smoke_artifacts", side_effect=fake_download),
            ):
                result = verify_promoted.find_verified_upstream(
                    repo="Ampersand-Game-Studios/gms-mcp",
                    target_branch="main",
                    head_tree=tree_sha,
                    require_certification=True,
                    output_dir=out_dir,
                )

            self.assertTrue(result["verified"], result)
            self.assertEqual(result["certified_revision"], dev_sha)
            self.assertEqual(result["upstream_run_id"], 1000)
            self.assertEqual(result["upstream_branch"], "dev")
            origin = json.loads((out_dir / verify_promoted.ORIGIN_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(origin["certified_revision"], dev_sha)
            self.assertEqual(origin["certified_tree"], tree_sha)
            self.assertEqual(len(list(out_dir.glob("real_gamemaker_smoke-*.json"))), 6)


class TestMultiRuntimeSetup(unittest.TestCase):
    def test_install_runtimes_fetches_license_once_and_installs_all_requested_versions(self):
        calls: list[list[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            github_env = root / "github-env"
            github_env.touch()
            host = setup_ci.HOST_CONFIGS[("Linux", "x64")]

            def fake_download(url: str, sha: str, dest: Path) -> None:
                dest.write_bytes(b"zip")

            def fake_extract(archive: Path, dest: Path) -> None:
                igor = dest / host.bootstrap_igor
                igor.parent.mkdir(parents=True, exist_ok=True)
                igor.write_text("#!/bin/sh\n", encoding="utf-8")

            def fake_run_private(cmd: list[str], *, cwd: Path, timeout: int, failure: str) -> None:
                calls.append(cmd)
                if "FetchLicense" in cmd:
                    license_arg = next(a for a in cmd if a.startswith("-of="))
                    license_path = Path(license_arg.split("=", 1)[1])
                    license_path.write_text("ephemeral-license", encoding="utf-8")
                elif "Install" in cmd:
                    rp_arg = next(a for a in cmd if a.startswith("/rp="))
                    runtime_root = Path(rp_arg.split("=", 1)[1])
                    version = cmd[-1]
                    runtime_dir = runtime_root / f"runtime-{version}"
                    (runtime_dir / "manifest").mkdir(parents=True, exist_ok=True)
                    (runtime_dir / "receipt.json").write_text("{}", encoding="utf-8")
                    igor = runtime_dir / host.runtime_igor
                    igor.parent.mkdir(parents=True, exist_ok=True)
                    igor.write_text("#!/bin/sh\n", encoding="utf-8")

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "GAMEMAKER_ACCESS_KEY": "secret-access-key",
                        "RUNNER_TEMP": str(root),
                        "GITHUB_ENV": str(github_env),
                    },
                    clear=False,
                ),
                mock.patch.object(setup_ci, "detect_host_config", return_value=host),
                mock.patch.object(setup_ci, "_download_verified", side_effect=fake_download),
                mock.patch.object(setup_ci, "_extract_verified_zip", side_effect=fake_extract),
                mock.patch.object(setup_ci, "_run_private", side_effect=fake_run_private),
            ):
                slug = setup_ci.install_runtimes(["2024.14.4.268", "2026.1.1.30"])

            self.assertEqual(slug, "linux")
            fetch_calls = [c for c in calls if "FetchLicense" in c]
            install_calls = [c for c in calls if "Install" in c]
            self.assertEqual(len(fetch_calls), 1)
            self.assertEqual(len(install_calls), 2)
            self.assertEqual({c[-1] for c in install_calls}, {"2024.14.4.268", "2026.1.1.30"})


class TestMergeQualityShards(unittest.TestCase):
    def test_merge_shard_artifacts_combines_junit_and_runs_coverage_combine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shards = root / "shards"
            (shards / "shard-1").mkdir(parents=True)
            (shards / "shard-2").mkdir(parents=True)
            (shards / "shard-1" / "pytest_results-1.xml").write_text(
                '<testsuites><testsuite name="s1" tests="3" failures="0" errors="0" skipped="0" time="1.0"><testcase name="a"/></testsuite></testsuites>',
                encoding="utf-8",
            )
            (shards / "shard-2" / "pytest_results-2.xml").write_text(
                '<testsuite name="s2" tests="2" failures="0" errors="0" skipped="0" time="0.5"><testcase name="b"/></testsuite>',
                encoding="utf-8",
            )
            (shards / "shard-1" / ".coverage.1").write_text("dummy", encoding="utf-8")
            (shards / "shard-2" / ".coverage.2").write_text("dummy", encoding="utf-8")
            (root / "gamemaker").mkdir()
            paths = {
                "root": root,
                "output_dir": root / "out",
                "junit_xml": root / "out" / "pytest_results.xml",
                "coverage_xml": root / "out" / "coverage.xml",
                "cov_config": root / "pyproject.toml",
                "gamemaker_dir": root / "gamemaker",
            }
            fake_ok = mock.Mock(returncode=0)
            with mock.patch.object(quality_reports, "run_command", return_value=fake_ok) as run_mock:
                rc = quality_reports.merge_shard_artifacts(shards, paths)

            self.assertEqual(rc, 0)
            parsed = quality_reports.parse_junit(paths["junit_xml"])
            self.assertEqual(parsed["tests"], 5)
            self.assertEqual(parsed["passed"], 5)
            self.assertEqual(run_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
