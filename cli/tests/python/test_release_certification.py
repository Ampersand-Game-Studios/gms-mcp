from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.setup_gamemaker_ci import APPROVED_RUNTIME_FEEDS, HOST_CONFIGS, _run_private
from scripts.verify_release_certification import REQUIRED_CERTIFICATIONS, _runtime_version_matches, verify_reports


REPO_ROOT = Path(__file__).resolve().parents[3]


def _report(name: str, *, host_platform: str = "macos", status: str = "passed") -> dict:
    passed = status == "passed"
    version = "2026.1.0.100" if name == "gm-2026-lts" else "2024.14.4.268"
    source_suffix = "2026" if name == "gm-2026-lts" else "2024"
    return {
        "ok": passed,
        "status": status,
        "fixture": {
            "name": name,
            "host_platform": host_platform,
            "expected_runtime_version": version,
            "source_yyp_name": f"Fixture{source_suffix}.yyp",
            "source_yyp_sha256": source_suffix * 16,
            "source_ide_version": f"{source_suffix}.0.0.1",
        },
        "runtime": {
            "ok": passed,
            "version": version if passed else "",
            "channel": "lts" if name == "gm-2026-lts" else "stable",
        },
        "checks": {
            "high_risk_mutation_compiled": passed,
            "batchable_mutation_deferred": passed,
            "deferred_batch_flushed": passed,
            "collision_reference_emitted": passed,
            "collision_event_compiled": passed,
            "collision_target_rename_schema": passed,
            "collision_target_rename_compiled": passed,
            "room_order_duplicate_delete_schema": passed,
            "room_order_changes_compiled": passed,
            "resolve_cancel_left_existing_asset": passed,
            "resolve_alternative_name_compiled": passed,
            "resolve_texture_reassignment_compiled": passed,
            "visual_edit_compiled_and_undone": passed,
            "gml_refactor_compiled_and_undone": passed,
            "resolve_dependency_delete_cancelled": passed,
        },
    }


class TestReleaseCertification(unittest.TestCase):
    def test_runtime_expectations_are_exact_unless_they_contain_a_glob(self):
        self.assertTrue(_runtime_version_matches("2024.14.4.268", "2024.14.4.268"))
        self.assertFalse(_runtime_version_matches("2024.14.4.268999", "2024.14.4.268"))
        self.assertTrue(_runtime_version_matches("2024.14.4.268", "2024.*"))

    def test_all_required_real_fixtures_must_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for certification_id in REQUIRED_CERTIFICATIONS:
                host_platform, name = certification_id.split("-", 1)
                (root / f"real_gamemaker_smoke-{certification_id}.json").write_text(
                    json.dumps(_report(name, host_platform=host_platform)),
                    encoding="utf-8",
                )

            self.assertEqual(verify_reports(root, list(REQUIRED_CERTIFICATIONS)), [])

    def test_source_yyp_name_must_not_expose_a_host_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024")
            payload["fixture"]["source_yyp_name"] = "C:\\fixtures\\gm-2024\\Fixture2024.yyp"
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024"])

        self.assertTrue(any("privacy-safe filename" in error for error in errors))

    def test_skipped_or_missing_fixture_blocks_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(
                json.dumps(_report("gm-2024", status="skipped")), encoding="utf-8"
            )

            errors = verify_reports(root, ["macos-gm-2024", "macos-gm-2026-lts"])

        self.assertTrue(any("did not pass" in error for error in errors))
        self.assertTrue(any("Missing" in error for error in errors))

    def test_missing_semantic_check_blocks_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024")
            payload["checks"]["deferred_batch_flushed"] = False
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024"])

        self.assertEqual(len(errors), 1)
        self.assertIn("deferred_batch_flushed", errors[0])

    def test_runtime_must_match_exact_fixture_expectation_not_only_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024")
            payload["fixture"]["expected_runtime_version"] = "2024.14.4.999"
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024"])

        self.assertTrue(any("does not match configured expectation" in error for error in errors))

    def test_different_fixtures_with_same_source_yyp_hash_block_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = {name: _report(name) for name in ("gm-2024", "gm-2026-lts")}
            reports["gm-2026-lts"]["fixture"]["source_yyp_sha256"] = reports["gm-2024"]["fixture"]["source_yyp_sha256"]
            for name, payload in reports.items():
                (root / f"real_gamemaker_smoke-{name}.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024", "macos-gm-2026-lts"])

        self.assertTrue(any("Different real GameMaker fixtures must have distinct" in error for error in errors))

    def test_same_fixture_must_be_identical_on_every_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            macos = _report("gm-2024", host_platform="macos")
            windows = _report("gm-2024", host_platform="windows")
            windows["fixture"]["source_yyp_sha256"] = "a" * 64
            (root / "real_gamemaker_smoke-macos-gm-2024.json").write_text(json.dumps(macos), encoding="utf-8")
            (root / "real_gamemaker_smoke-windows-gm-2024.json").write_text(json.dumps(windows), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024", "windows-gm-2024"])

        self.assertTrue(any("same source YYP SHA-256 on every platform" in error for error in errors))

    def test_missing_host_platform_blocks_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024")
            del payload["fixture"]["host_platform"]
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024"])

        self.assertTrue(any("invalid host platform" in error for error in errors))

    def test_wrong_source_ide_version_blocks_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2026-lts")
            payload["fixture"]["source_ide_version"] = "2024.14.3.217"
            (root / "real_gamemaker_smoke-gm-2026-lts.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2026-lts"])

        self.assertTrue(any("source IDEVersion" in error and "expected 2026.*" in error for error in errors))

    def test_missing_source_provenance_blocks_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _report("gm-2024")
            del payload["fixture"]["source_yyp_sha256"]
            (root / "real_gamemaker_smoke-gm-2024.json").write_text(json.dumps(payload), encoding="utf-8")

            errors = verify_reports(root, ["macos-gm-2024"])

        self.assertTrue(any("missing source provenance" in error and "source_yyp_sha256" in error for error in errors))

    def test_publish_workflow_is_ci_and_real_smoke_gated(self):
        publish = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
        triggers = publish[publish.index("\non:\n") : publish.index("\npermissions:")]

        # Publishing runs on the push itself so the attestation names the built commit;
        # a workflow_run runs in main's context, and a manual dispatch could skip CI.
        self.assertIn("  push:", triggers)
        self.assertNotIn("workflow_run:", triggers)
        self.assertNotIn("workflow_dispatch", publish)
        self.assertNotIn("workflow_run.", publish)
        self.assertIn("vars.GMS_MCP_REAL_SMOKE_ENABLED == 'true'", publish)
        self.assertIn('--commit "$SHA"', publish)
        self.assertIn('if [ "$conclusion" = "success" ]; then', publish)
        self.assertIn("if: needs.wait_for_ci.outputs.ci_passed == 'true'", publish)
        self.assertIn("verify_release_certification.py", publish)
        self.assertIn("run-id: ${{ needs.wait_for_ci.outputs.ci_run_id }}", publish)
        self.assertIn('--expected-revision "${{ github.sha }}"', publish)
        self.assertEqual(publish.count("id-token: write"), 1)
        # Version selection and upload stay in one serialized run per branch.
        self.assertIn("concurrency:\n  group: pypi-publish-${{ github.ref }}\n  cancel-in-progress: false\n", publish)
        self.assertEqual(publish.count("concurrency:"), 1)
        self.assertIn("pypa/gh-action-pypi-publish@", publish)
        self.assertNotIn("Verify PyPI project exists", publish)
        self.assertNotIn("first upload manually", publish)

    def test_ci_covers_every_promotion_branch(self):
        ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

        for branch in ("dev", "pre-release", "main"):
            self.assertGreaterEqual(ci.count(f'- "{branch}"'), 2)
        self.assertIn("workflow_dispatch:", ci)
        self.assertIn("run_real_gamemaker_smoke:", ci)
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.run_real_gamemaker_smoke", ci)
        self.assertIn("environment: gamemaker-ci", ci)
        self.assertIn("runner: macos-15", ci)
        self.assertIn("runner: windows-2025", ci)
        self.assertIn("runner: ubuntu-24.04", ci)
        self.assertIn("runs-on: ${{ matrix.runner }}", ci)
        self.assertIn("GAMEMAKER_ACCESS_KEY: ${{ secrets.GAMEMAKER_ACCESS_KEY }}", ci)
        self.assertIn("scripts/setup_gamemaker_ci.py", ci)
        self.assertNotIn("self-hosted", ci)
        self.assertNotIn("GMS_MCP_REAL_SMOKE_RUNNER_LABELS", ci)
        self.assertIn("REAL_GAMEMAKER_SMOKE_ENABLED: ${{ vars.GMS_MCP_REAL_SMOKE_ENABLED }}", ci)
        self.assertIn(
            "MANUAL_REAL_GAMEMAKER_SMOKE_REQUESTED: ${{ inputs.run_real_gamemaker_smoke }}",
            ci,
        )
        self.assertIn("REAL_GAMEMAKER_SMOKE_RESULT: ${{ needs.real_gamemaker_smoke.result }}", ci)
        self.assertIn('[ "$EVENT_NAME" = "workflow_dispatch" ]', ci)
        self.assertIn('elif [ "$REAL_GAMEMAKER_SMOKE_RESULT" != "skipped" ]; then', ci)
        self.assertIn("ruff format --check .", ci)
        self.assertNotIn("vars[matrix.project_var]", ci)
        self.assertNotIn("GMS_MCP_REAL_SMOKE_PROJECT", ci)
        self.assertNotIn("project_env", ci)
        self.assertIn("--expected-runtime-version", ci)
        self.assertIn("--privacy-safe-output", ci)
        self.assertIn("--cleanup", ci)
        self.assertIn("astral-sh/setup-uv@", ci)
        self.assertIn("uv sync --frozen", ci)
        self.assertNotIn("pip install", ci)

    def test_gamemaker_ci_setup_is_pinned_and_suppresses_private_vendor_output(self):
        self.assertEqual(
            set(HOST_CONFIGS.keys()),
            {("Darwin", "arm64"), ("Windows", "x64"), ("Linux", "x64")},
        )
        seen_hashes: set[str] = set()
        for host in HOST_CONFIGS.values():
            self.assertRegex(host.bootstrap_url, r"^https://gms\.yoyogames\.com/igor_[a-z0-9-]+\.zip$")
            self.assertRegex(host.bootstrap_sha256, r"^[0-9a-f]{64}$")
            seen_hashes.add(host.bootstrap_sha256)
        self.assertEqual(len(seen_hashes), len(HOST_CONFIGS))

        self.assertTrue(APPROVED_RUNTIME_FEEDS)
        for runtime_version, feed_url in APPROVED_RUNTIME_FEEDS.items():
            self.assertRegex(runtime_version, r"^\d{4}\.\d+\.\d+\.\d+$")
            self.assertRegex(feed_url, r"^https://gms\.yoyogames\.com/.+\.rss$")

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_runtimes = set(re.findall(r"expected_runtime(?:_[a-z0-9_]+)?:\s*([0-9.]+)", ci_text))
        self.assertEqual(ci_runtimes, set(APPROVED_RUNTIME_FEEDS.keys()))

        with patch("scripts.setup_gamemaker_ci.subprocess.run") as run_mock:
            run_mock.return_value = subprocess.CompletedProcess(args=["igor"], returncode=0)
            _run_private(["igor"], cwd=REPO_ROOT, timeout=30, failure="failed")
        self.assertEqual(run_mock.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run_mock.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run_mock.call_args.kwargs["stderr"], subprocess.DEVNULL)

        setup = (REPO_ROOT / "scripts" / "setup_gamemaker_ci.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.pop("GAMEMAKER_ACCESS_KEY", None)', setup)
        self.assertIn("license_file.chmod(0o600)", setup)
        self.assertNotIn("set -x", setup)


if __name__ == "__main__":
    unittest.main()
