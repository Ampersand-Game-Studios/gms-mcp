"""Local Streamable HTTP authentication primitives."""

from __future__ import annotations

import hashlib
import hmac
import re
import sys
import time
from collections.abc import Callable
from typing import Any

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_MINIMUM_TOKEN_LENGTH = 32
_MAXIMUM_TOKEN_LENGTH = 4096
_BEARER_TOKEN = re.compile(r"^[A-Za-z0-9._~+/\-]+={0,2}$")


def validate_local_bearer_token(token: str) -> None:
    """Reject bearer tokens that are weak or invalid for an HTTP header."""
    if not _MINIMUM_TOKEN_LENGTH <= len(token) <= _MAXIMUM_TOKEN_LENGTH:
        raise ValueError("The local HTTP bearer token has an invalid length.")
    if _BEARER_TOKEN.fullmatch(token) is None:
        raise ValueError("The local HTTP bearer token contains invalid bearer-token characters.")


class LocalBearerTokenVerifier:
    """Verify one locally configured bearer token without retaining its plaintext."""

    def __init__(self, token: str, resource_url: AnyHttpUrl) -> None:
        validate_local_bearer_token(token)
        self._token_digest = hashlib.sha256(token.encode("utf-8")).digest()
        self._resource_url = str(resource_url)

    async def verify_token(self, token: str) -> AccessToken | None:
        candidate_digest = hashlib.sha256(token.encode("utf-8")).digest()
        if not hmac.compare_digest(candidate_digest, self._token_digest):
            return None
        return AccessToken(token="", client_id="gms-mcp-local-http", scopes=[], resource=self._resource_url)


def local_bearer_auth(token: str, issuer_url: str) -> tuple[AuthSettings, LocalBearerTokenVerifier]:
    """Create SDK-native Bearer authentication for a loopback HTTP endpoint."""
    resource_url = AnyHttpUrl(issuer_url)
    return (
        AuthSettings(issuer_url=resource_url, resource_server_url=resource_url, validate_token_resource=True),
        LocalBearerTokenVerifier(token, resource_url),
    )


# Refusals worth a line on stderr: someone without the token, or a page or proxy that is not the
# configured client, is reaching the server. Reasons name the rule, never the request's contents.
_REFUSAL_REASONS = {
    401: "missing or wrong bearer token",
    403: "forbidden, such as an Origin that is not the configured loopback origin",
    413: "request body over the size limit",
    421: "Host that is not the configured loopback address",
}
REFUSAL_LOG_INTERVAL_SECONDS = 10.0


class RefusalLogMiddleware:
    """Write one stderr line when the HTTP transport refuses a request, at most one per status per interval."""

    def __init__(self, app: ASGIApp, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self._clock = clock
        self._last: dict[int, tuple[float, int]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_and_note(message: Message) -> None:
            if message["type"] == "http.response.start":
                self._note(int(message["status"]))
            await send(message)

        await self.app(scope, receive, send_and_note)

    def _note(self, status: int) -> None:
        reason = _REFUSAL_REASONS.get(status)
        if reason is None:
            return
        now = self._clock()
        last = self._last.get(status)
        if last is not None and now - last[0] < REFUSAL_LOG_INTERVAL_SECONDS:
            self._last[status] = (last[0], last[1] + 1)
            return
        held = last[1] if last is not None else 0
        self._last[status] = (now, 0)
        more = f" ({held} more since the last report)" if held else ""
        sys.stderr.write(f"gms-mcp server: refused an HTTP request with {status}: {reason}{more}.\n")
        sys.stderr.flush()


class RefusalLoggingMCPServer(MCPServer):
    """MCPServer whose Streamable HTTP app reports refused requests on stderr."""

    def streamable_http_app(self, *args: Any, **kwargs: Any) -> Starlette:
        app = super().streamable_http_app(*args, **kwargs)
        app.add_middleware(RefusalLogMiddleware)
        return app
