"""Bounded HTTP reads shared by the documentation fetcher and the update check."""

from __future__ import annotations

import http.client
import urllib.request
from typing import Any


class BodylessRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects without reading their bodies.

    The standard handler reads a redirect's whole body before following it, with no size
    limit. A redirect needs only its Location header, so the body is discarded unread.
    """

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[no-untyped-def]
        fp.close()
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def read_limited(response: Any, limit: int) -> bytes:
    """Read a whole response of at most ``limit`` bytes, refusing a larger or truncated one."""
    body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f"response is larger than {limit} bytes")
    # http.client returns a short body when the connection ends early on a sized response.
    remaining = getattr(response, "length", None)
    if isinstance(remaining, int) and remaining > 0:
        raise http.client.IncompleteRead(body, remaining)
    return body
