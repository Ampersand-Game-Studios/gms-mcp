"""
Search and lookup functions for GML documentation.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from gms_helpers.bounded_regex import search_many
from typing import Any, Dict, List, Optional

from .cache import CachedDoc, DocCache, FunctionIndexEntry
from .fetcher import IndexProgress, fetch_function_doc, fetch_function_index


def lookup(
    function_name: str,
    force_refresh: bool = False,
    progress: Optional[IndexProgress] = None,
) -> Dict[str, Any]:
    """
    Look up documentation for a specific GML function.

    Args:
        function_name: The name of the function to look up.
        force_refresh: If True, bypass cache and fetch fresh data.

    Returns:
        Dictionary with function documentation or error info.
    """
    cache = DocCache()
    name_lower = function_name.lower().strip()

    # Try exact match first
    doc = fetch_function_doc(name_lower, cache, force_refresh, progress=progress)

    if doc is not None:
        return {
            "ok": True,
            "name": doc.name,
            "category": doc.category,
            "subcategory": doc.subcategory,
            "url": doc.url,
            "description": doc.description,
            "syntax": doc.syntax,
            "parameters": doc.parameters,
            "returns": doc.returns,
            "examples": doc.examples,
            "cached": not force_refresh,
        }

    # Try fuzzy matching
    index = fetch_function_index(cache, progress=progress)
    suggestions = _find_similar_names(name_lower, list(index.keys()), limit=5)

    return {
        "ok": False,
        "error": f"Function '{function_name}' not found",
        "error_code": "function_not_found",
        "suggestions": suggestions,
    }


def _may_be_similar(letters: Counter[str], length: int, name: str) -> bool:
    """Whether the letters two names share leave room for a similarity ratio above 0.6."""
    enough = 0.3 * (length + len(name))
    return min(length, len(name)) > enough and (
        sum(min(count, name.count(letter)) for letter, count in letters.items()) > enough
    )


def search(
    query: str,
    category: Optional[str] = None,
    limit: int = 20,
    progress: Optional[IndexProgress] = None,
) -> Dict[str, Any]:
    """
    Search for GML functions matching a query.

    Args:
        query: Search query (matches function names and descriptions).
        category: Optional category filter.
        limit: Maximum number of results to return.

    Returns:
        Dictionary with search results.
    """
    cache = DocCache()
    index = fetch_function_index(cache, progress=progress)

    query_lower = query.lower().strip()
    letters = Counter(query_lower)
    results: List[Dict[str, Any]] = []

    # Score and filter functions
    scored: List[tuple] = []
    for name, entry in index.items():
        # Category filter
        if category:
            cat_lower = category.lower()
            if cat_lower not in entry.category.lower() and cat_lower not in entry.subcategory.lower():
                continue

        # Calculate relevance score
        score = 0

        # Exact name match
        if name == query_lower:
            score += 100

        # Name starts with query
        elif name.startswith(query_lower):
            score += 50

        # Name contains query
        elif query_lower in name:
            score += 30

        # Query words in name
        else:
            words = query_lower.split()
            for word in words:
                if word in name:
                    score += 10

        # Fuzzy match on name
        if score == 0 and _may_be_similar(letters, len(query_lower), name):
            ratio = difflib.SequenceMatcher(None, query_lower, name).ratio()
            if ratio > 0.6:
                score += int(ratio * 20)

        if score > 0:
            scored.append((score, entry))

    # Sort by score descending, then by name
    scored.sort(key=lambda x: (-x[0], x[1].name))

    # Take top results
    for score, entry in scored[:limit]:
        results.append(
            {
                "name": entry.name,
                "category": entry.category,
                "subcategory": entry.subcategory,
                "url": entry.url,
                "score": score,
            }
        )

    return {
        "ok": True,
        "query": query,
        "category_filter": category,
        "count": len(results),
        "results": results,
    }


def list_functions(
    category: Optional[str] = None,
    pattern: Optional[str] = None,
    limit: int = 100,
    progress: Optional[IndexProgress] = None,
) -> Dict[str, Any]:
    """
    List GML functions, optionally filtered by category or pattern.

    Args:
        category: Filter by category name (partial match).
        pattern: Filter by regex pattern on function name.
        limit: Maximum number of results.

    Returns:
        Dictionary with function list.
    """
    cache = DocCache()
    index = fetch_function_index(cache, progress=progress)

    results: List[Dict[str, Any]] = []
    entries = [
        (name, entry)
        for name, entry in sorted(index.items(), key=lambda x: x[1].name)
        if not category or category.lower() in entry.category.lower() or category.lower() in entry.subcategory.lower()
    ]
    if pattern:
        try:
            matches = search_many(pattern, [name for name, _ in entries], flags=re.IGNORECASE, max_matches=limit)
            entries = [entries[index] for index, _ in matches]
        except re.error as exc:
            return {"ok": False, "error": f"Invalid regex pattern: {exc}"}
        except ValueError as exc:
            return {"ok": False, "error": f"Regex search failed: {exc}"}
    for name, entry in entries:
        results.append(
            {
                "name": entry.name,
                "category": entry.category,
                "subcategory": entry.subcategory,
            }
        )

        if len(results) >= limit:
            break

    return {
        "ok": True,
        "category_filter": category,
        "pattern_filter": pattern,
        "count": len(results),
        "total_in_index": len(index),
        "results": results,
    }


def list_categories(progress: Optional[IndexProgress] = None) -> Dict[str, Any]:
    """
    List all available function categories.

    Returns:
        Dictionary with category list.
    """
    cache = DocCache()
    index = fetch_function_index(cache, progress=progress)

    # Collect unique categories
    categories: Dict[str, Dict[str, Any]] = {}

    for entry in index.values():
        cat = entry.category
        subcat = entry.subcategory

        if cat not in categories:
            categories[cat] = {"_total": 0, "_subcategories": {}}

        categories[cat]["_total"] += 1

        if subcat:
            if subcat not in categories[cat]["_subcategories"]:
                categories[cat]["_subcategories"][subcat] = 0
            categories[cat]["_subcategories"][subcat] += 1

    # Format output
    result_list = []
    for cat, data in sorted(categories.items()):
        item = {
            "name": cat,
            "function_count": data["_total"],
        }
        if data["_subcategories"]:
            item["subcategories"] = [
                {"name": sub, "count": count} for sub, count in sorted(data["_subcategories"].items())
            ]
        result_list.append(item)

    return {
        "ok": True,
        "count": len(result_list),
        "categories": result_list,
    }


def _find_similar_names(query: str, names: List[str], limit: int = 5) -> List[str]:
    """Find names similar to the query using fuzzy matching."""
    # Get close matches
    matches = difflib.get_close_matches(query, names, n=limit, cutoff=0.4)

    # Also add prefix matches
    prefix_matches = [n for n in names if n.startswith(query[:3]) and n not in matches]
    matches.extend(prefix_matches[: limit - len(matches)])

    return matches[:limit]
