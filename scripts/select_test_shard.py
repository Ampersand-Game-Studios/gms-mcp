#!/usr/bin/env python3
"""Deterministically partition pytest test files into balanced CI shards."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

EXCLUDED_FILES = frozenset({"test_final_verification.py"})
# Seconds per slow file, measured on a Windows CI runner. Only balance depends on it, so it can go stale safely.
SECONDS_FILE = Path(__file__).with_name("test_shard_seconds.json")
DEFAULT_SECONDS = 1


def select_shard(tests_dir: Path, shard_index: int, shard_total: int) -> list[Path]:
    """Assign every test_*.py file to exactly one balanced shard (1-based index)."""
    if shard_total < 1:
        raise ValueError("shard_total must be >= 1")
    if not 1 <= shard_index <= shard_total:
        raise ValueError(f"shard_index must be between 1 and {shard_total}")

    seconds: dict[str, int] = json.loads(SECONDS_FILE.read_text(encoding="utf-8"))
    candidates = sorted(
        (path for path in tests_dir.glob("test_*.py") if path.is_file() and path.name not in EXCLUDED_FILES),
        key=lambda path: (-seconds.get(path.name, DEFAULT_SECONDS), path.name),
    )

    bucket_weights = [0] * shard_total
    buckets: list[list[Path]] = [[] for _ in range(shard_total)]
    for path in candidates:
        lightest = min(range(shard_total), key=lambda idx: (bucket_weights[idx], idx))
        buckets[lightest].append(path)
        bucket_weights[lightest] += seconds.get(path.name, DEFAULT_SECONDS)

    return sorted(buckets[shard_index - 1], key=lambda path: path.name)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests-dir", type=Path, default=Path("cli/tests/python"))
    parser.add_argument("--index", type=int, required=True, help="1-based shard index")
    parser.add_argument("--total", type=int, required=True, help="Total shard count")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    selected = select_shard(args.tests_dir, args.index, args.total)
    for path in selected:
        print(path.as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
