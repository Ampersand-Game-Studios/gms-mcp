"""The GML docs index is cached after a partial fetch, retries failed pages later, and shows progress (DOCS-01, DOCS-03)."""

from __future__ import annotations

import importlib
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gms_helpers.commands import doc_commands
from gms_helpers.gml_docs import cache as cache_mod
from gms_helpers.gml_docs import fetcher
from gms_helpers.gml_docs.cache import DocCache
from gms_helpers.gml_docs.fetcher import CATEGORY_PAGES, IndexParser, fetch_function_index

search = importlib.import_module("gms_helpers.gml_docs.search")

FAILING_PAGE = "Drawing/Text/Text.htm"


class FakeManual:
    """Serves one function per category page; pages in ``down`` fail like a dropped request."""

    def __init__(self, down=()):
        self.down = set(down)
        self.requests: list[str] = []

    def __call__(self, url: str, timeout: float = 30.0) -> str:
        page = url.split("GML_Reference/", 1)[1]
        self.requests.append(page)
        if page in self.down:
            raise RuntimeError(f"HTTP error 403 fetching {url}: Forbidden")
        stem = page.rsplit("/", 1)[-1].removesuffix(".htm").lower()
        # A relative link out of the page, as the real Strings page has.
        return f"<a href='{stem}_fn.htm'>{stem}_fn</a><a href='../Other/Other_Page.htm'>{stem}_other</a>"


def _fetch(manual: FakeManual, cache: DocCache, **kwargs):
    with patch.object(fetcher, "_fetch_url", side_effect=manual):
        return fetch_function_index(cache, **kwargs)


def test_partial_fetch_is_cached_and_not_refetched(tmp_path):
    cache = DocCache(tmp_path)
    manual = FakeManual(down={FAILING_PAGE})

    first = _fetch(manual, cache)
    assert len(manual.requests) == len(CATEGORY_PAGES)
    data = json.loads((tmp_path / "index.json").read_text())
    assert data["failed_pages"] == [FAILING_PAGE]
    assert set(data["entries"]) == set(first)

    # A new process (fresh DocCache) reads the saved index without touching the network.
    manual.requests.clear()
    second = _fetch(manual, DocCache(tmp_path))
    assert manual.requests == []
    assert set(second) == set(first)


def test_failed_pages_are_retried_after_the_retry_interval(tmp_path):
    cache = DocCache(tmp_path)
    _fetch(FakeManual(down={FAILING_PAGE}), cache)
    original_cached_at = cache.get_index_cached_at()

    later = time.time() + cache_mod.FAILED_PAGE_RETRY_SECONDS + 1
    manual = FakeManual()
    with patch.object(cache_mod.time, "time", return_value=later):
        index = _fetch(manual, DocCache(tmp_path))

    assert manual.requests == [FAILING_PAGE]
    assert "text_fn" in index
    data = json.loads((tmp_path / "index.json").read_text())
    assert data["failed_pages"] == []
    assert "text_fn" in data["entries"]
    # Retrying failed pages does not count as a full refresh.
    assert data["cached_at"] == original_cached_at


def test_offline_fetch_saves_nothing(tmp_path):
    cache = DocCache(tmp_path)
    manual = FakeManual(down={page for _, _, page in CATEGORY_PAGES})
    assert _fetch(manual, cache) == {}
    assert not (tmp_path / "index.json").exists()


def test_progress_reports_each_page_only_while_fetching(tmp_path):
    cache = DocCache(tmp_path)
    calls: list[tuple[int, int]] = []
    _fetch(FakeManual(), cache, progress=lambda done, total: calls.append((done, total)))
    total = len(CATEGORY_PAGES)
    assert calls == [(done, total) for done in range(total + 1)]

    calls.clear()
    _fetch(FakeManual(), DocCache(tmp_path), progress=lambda done, total: calls.append((done, total)))
    assert calls == []


def test_categories_have_no_dot_dot_names(tmp_path):
    cache = DocCache(tmp_path)
    _fetch(FakeManual(), cache)
    with patch.object(search, "DocCache", lambda: DocCache(tmp_path)):
        result = search.list_categories()
    names = [cat["name"] for cat in result["categories"]]
    subs = [sub["name"] for cat in result["categories"] for sub in cat.get("subcategories", [])]
    assert ".." not in names and ".." not in subs
    assert all("_" not in name for name in subs)

    parser = IndexParser("https://manual.gamemaker.io/monthly/en/GameMaker_Language/GML_Reference/Strings/Strings.htm")
    parser.feed("<a href='../Asset_Management/Instances/Instances.htm'>instances</a>")
    assert parser.functions["instances"].category == "Instances"
    assert parser.functions["instances"].subcategory == "Asset Management"


def test_cli_progress_goes_to_stderr_not_stdout(tmp_path, capsys):
    with (
        patch.object(fetcher, "_fetch_url", side_effect=FakeManual()),
        patch.object(search, "DocCache", lambda: DocCache(tmp_path)),
    ):
        result = doc_commands.handle_doc_categories(SimpleNamespace())
    out, err = capsys.readouterr()
    assert result.success
    assert f"[INFO] Fetching the GML manual index ({len(CATEGORY_PAGES)} pages)..." in err
    assert "Fetching" not in out
    assert "GML Documentation Categories" in out


def test_cli_progress_rewrites_one_line_on_a_terminal():
    stream = io.StringIO()
    stream.isatty = lambda: True
    with patch.object(sys, "stderr", stream):
        doc_commands._index_progress(0, 2)
        doc_commands._index_progress(1, 2)
        doc_commands._index_progress(2, 2)
    assert stream.getvalue() == (
        "\r[INFO] Fetching the GML manual index: 0/2 pages"
        "\r[INFO] Fetching the GML manual index: 1/2 pages"
        "\r[INFO] Fetching the GML manual index: 2/2 pages\n"
    )


def test_index_reads_the_section_pages_that_list_each_function():
    # Functions are linked only from their own section's page; these sections were missing,
    # so lookups for e.g. layer_create, font_add and game_set_speed failed as "not found".
    pages = {page for _, _, page in CATEGORY_PAGES}
    for page in (
        "Asset_Management/Rooms/General_Layer_Functions/General_Layer_Functions.htm",
        "Asset_Management/Fonts/Fonts.htm",
        "General_Game_Control/General_Game_Control.htm",
        "Asset_Management/Objects/Object_Events/Generating_Object_Events.htm",
        "Cameras_And_Display/The_Game_Window/The_Game_Window.htm",
    ):
        assert page in pages
    assert len(pages) == len(CATEGORY_PAGES), "a page is listed twice"
    assert all("_" not in sub and "_" not in category for category, sub, _ in CATEGORY_PAGES)
