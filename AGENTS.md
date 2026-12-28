# AGENTS.md

## Scope

This file applies to the `gms-mcp` repository root.

- Use the `gms-mcp` repository root (the directory containing this file) as the working repo.
- The parent folder is a separate empty git repo and should not be used for project changes.

## Branch Policy

- Do feature and fix work on `dev`.
- Promote changes by merging `dev -> pre-release -> main`.
- Do not push ad-hoc commits directly to `main`.

## Required Validation Before Promotion

- Run full parallel test suite, coverage gates, and quality reports:
  - `uv run --frozen python3 scripts/generate_quality_reports.py`
- For a fast parallel full-suite run without coverage:
  - `uv run --frozen python3 cli/tests/python/run_all_tests.py`
- Run standalone required-suite verification gate (excluded from default pytest collection):
  - `uv run --frozen python3 -m pytest cli/tests/python/test_final_verification.py`
- Run lint and type checks:
  - `uv run --frozen ruff check .`
  - `uv run --frozen ruff format --check .`
  - `uv run --frozen pyright`
- After changing an MCP tool or `gms` command, regenerate and check the public contract (see `documentation/RELEASING.md`):
  - `uv run --frozen python3 scripts/public_contract.py`
  - `uv run --frozen python3 scripts/public_contract.py --compare origin/main`
- When a tool's result changes, update its entry in `contracts/tool-outputs.json`, then run `uv run --frozen python3 scripts/public_contract.py` to regenerate the output schemas the tools list (the test suite fails a test whose tool result breaks either; drafting a new tool's entry is described in `documentation/RELEASING.md`).
- On a machine with GameMaker installed, run real compile smoke:
  - `uv run python3 scripts/run_real_gamemaker_smoke.py --fixture-name gm-2024 --expected-runtime-version 2024.14.4.268 --required`
  - `uv run python3 scripts/run_real_gamemaker_smoke.py --fixture-name gm-2026-lts --expected-runtime-version 2026.1.1.30 --required`
- For release-bound updates, confirm GitHub Actions `CI` passes on `main`.

## Codex App Changes

- If you change Codex setup/check behavior in `src/gms_mcp/install.py`, also update:
  - `cli/tests/python/test_install_polish.py`
  - `README.md` Codex usage docs
- Keep both human output (`--codex-check`) and machine output (`--codex-check-json`) deterministic.
- Preserve dry-run safety: no file writes for `--dry-run` or `--codex-dry-run-only`.
