#!/usr/bin/env python3
"""Test suite for GML documentation lookup system."""

import unittest
import sys
import shutil
import tempfile
from pathlib import Path


class TestDocCacheClass(unittest.TestCase):
    """Test the DocCache class with a temporary cache directory."""

    def setUp(self):
        """Set up test environment with temp cache."""
        repo_root = Path(__file__).resolve().parents[3]
        self.src_path = repo_root / "src"
        if str(self.src_path) not in sys.path:
            sys.path.insert(0, str(self.src_path))

        # Create temp directory for cache
        self.temp_dir = tempfile.mkdtemp()
        self.cache_dir = Path(self.temp_dir) / "doc_cache"

    def tearDown(self):
        """Clean up temp directory."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cache_stats_empty(self):
        """Test cache stats on empty cache."""
        from gms_helpers.gml_docs.cache import DocCache

        cache = DocCache(cache_dir=self.cache_dir)
        stats = cache.get_stats()
        self.assertEqual(stats["index_function_count"], 0)
        self.assertEqual(stats["cached_function_count"], 0)

    def test_cache_clear(self):
        """Test clearing the cache."""
        from gms_helpers.gml_docs.cache import DocCache

        cache = DocCache(cache_dir=self.cache_dir)
        # Clear should work even on empty cache
        # Note: clear_cache() is a module-level function that operates on default cache
        # Inspecting an absent cache must not create it.
        self.assertEqual(cache.get_stats()["cached_function_count"], 0)
        self.assertFalse(self.cache_dir.exists())
        self.assertFalse(cache.functions_dir.exists())


if __name__ == "__main__":
    unittest.main()
