"""Public CLI contract for the local-only Streamable HTTP transport."""

from __future__ import annotations

import asyncio
import io
import os
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

from mcp.server.transport_security import TransportSecurityMiddleware
from starlette.requests import Request
from starlette.testclient import TestClient

from gms_mcp import gamemaker_mcp_server
from gms_mcp.server.http_security import (
    REFUSAL_LOG_INTERVAL_SECONDS,
    RefusalLoggingMCPServer,
    RefusalLogMiddleware,
    local_bearer_auth,
)

HTTP_BEARER_TOKEN = "q8F0Zvr2N3ukMiJ9cLeA5DwyX7sBpR4h"


class MCPV2HTTPTransportTests(unittest.TestCase):
    def test_loopback_streamable_http_uses_stateless_transport(self):
        server = MagicMock()
        with (
            patch.dict(os.environ, {"GMS_MCP_HTTP_BEARER_TOKEN": HTTP_BEARER_TOKEN}, clear=False),
            patch("gms_mcp.gamemaker_mcp_server.build_server", return_value=server) as build_server,
            patch("gms_mcp.gamemaker_mcp_server._record_mcp_event"),
        ):
            exit_code = gamemaker_mcp_server.main(
                ["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8765", "--path", "/gms"]
            )

        self.assertEqual(exit_code, 0)
        build_server.assert_called_once_with(
            http_auth_value=HTTP_BEARER_TOKEN,
            http_auth_issuer_url="http://127.0.0.1:8765/gms",
        )
        server.run.assert_called_once()
        (transport,) = server.run.call_args.args
        options = server.run.call_args.kwargs
        self.assertEqual(transport, "streamable-http")
        self.assertEqual(options["host"], "127.0.0.1")
        self.assertEqual(options["port"], 8765)
        self.assertEqual(options["streamable_http_path"], "/gms")
        self.assertTrue(options["stateless_http"])
        self.assertEqual(options["max_request_body_size"], gamemaker_mcp_server._HTTP_MAX_REQUEST_BODY_BYTES)
        security = options["transport_security"]
        self.assertTrue(security.enable_dns_rebinding_protection)
        self.assertEqual(security.allowed_hosts, ["127.0.0.1", "127.0.0.1:8765"])
        self.assertEqual(security.allowed_origins, ["http://127.0.0.1:8765"])

    def test_loopback_http_requires_bearer_token_before_server_construction(self):
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gms_mcp.gamemaker_mcp_server.build_server") as build_server,
            redirect_stderr(stderr),
        ):
            exit_code = gamemaker_mcp_server.main(["--transport", "streamable-http"])

        self.assertEqual(exit_code, 2)
        build_server.assert_not_called()
        self.assertIn("GMS_MCP_HTTP_BEARER_TOKEN", stderr.getvalue())

    def test_loopback_http_rejects_short_bearer_token_before_server_construction(self):
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"GMS_MCP_HTTP_BEARER_TOKEN": "too-short"}, clear=False),
            patch("gms_mcp.gamemaker_mcp_server.build_server") as build_server,
            redirect_stderr(stderr),
        ):
            exit_code = gamemaker_mcp_server.main(["--transport", "streamable-http"])

        self.assertEqual(exit_code, 2)
        build_server.assert_not_called()
        self.assertIn("32-4096", stderr.getvalue())

    def test_loopback_http_rejects_non_bearer_token_characters(self):
        stderr = io.StringIO()
        invalid_token = f"{'a' * 31}£"
        with (
            patch.dict(os.environ, {"GMS_MCP_HTTP_BEARER_TOKEN": invalid_token}, clear=False),
            patch("gms_mcp.gamemaker_mcp_server.build_server") as build_server,
            redirect_stderr(stderr),
        ):
            exit_code = gamemaker_mcp_server.main(["--transport", "streamable-http"])

        self.assertEqual(exit_code, 2)
        build_server.assert_not_called()
        self.assertIn("bearer-token characters", stderr.getvalue())

    def test_non_loopback_http_fails_closed_before_server_construction(self):
        stderr = io.StringIO()
        with patch("gms_mcp.gamemaker_mcp_server.build_server") as build_server, redirect_stderr(stderr):
            exit_code = gamemaker_mcp_server.main(["--transport", "streamable-http", "--host", "0.0.0.0"])

        self.assertEqual(exit_code, 2)
        build_server.assert_not_called()
        self.assertIn("restricted to loopback hosts", stderr.getvalue())

    def test_invalid_http_path_fails_closed(self):
        stderr = io.StringIO()
        with patch("gms_mcp.gamemaker_mcp_server.build_server") as build_server, redirect_stderr(stderr):
            exit_code = gamemaker_mcp_server.main(["--transport", "streamable-http", "--path", "mcp"])

        self.assertEqual(exit_code, 2)
        build_server.assert_not_called()
        self.assertIn("absolute URL path", stderr.getvalue())


def test_http_token_never_reaches_child_environments(tmp_path, monkeypatch):
    from gms_helpers import snapshot_build
    from gms_mcp.server import direct, subprocess_runner

    key = "GMS_MCP_HTTP_BEARER_TOKEN"
    monkeypatch.setenv(key, HTTP_BEARER_TOKEN)
    monkeypatch.setenv("GM_PROJECT_ROOT", str(tmp_path))
    (tmp_path / "Game.yyp").write_text("{}", encoding="utf-8")
    environments = {}

    def start(**kwargs):
        environments["startup"] = os.environ.copy()
        return MagicMock()

    with (
        patch.object(gamemaker_mcp_server, "build_server", side_effect=start),
        patch.object(gamemaker_mcp_server, "_record_mcp_event"),
    ):
        assert gamemaker_mcp_server.main(["--transport", "streamable-http"]) == 0

    # Even a launch override copied before startup must not put the token back.
    overrides = {key: HTTP_BEARER_TOKEN, "GMS_BRIDGE_PORT": "1234"}
    with patch.object(subprocess_runner, "_run_subprocess_async") as cli:
        asyncio.run(subprocess_runner._run_cli_async(["run", "compile"], str(tmp_path), extra_environment=overrides))
        environments["cli"] = cli.call_args.kwargs["env"]
    environments["worker"] = direct._worker_environment(None)
    with patch.object(snapshot_build.subprocess, "Popen") as child, patch.object(snapshot_build, "_end_process_tree"):
        snapshot_build.launch_mac_runner(tmp_path / "runner", tmp_path, tmp_path / "game", tmp_path, overrides)
        environments["game"] = child.call_args.kwargs["env"]
        child.return_value.wait.return_value = 0
        snapshot_build._default_run_igor(["igor"], tmp_path / "igor.log", 10)
        environments["igor"] = child.call_args.kwargs["env"]
    assert [name for name, env in environments.items() if key in env] == []
    assert environments["game"]["GMS_BRIDGE_PORT"] == environments["cli"]["GMS_BRIDGE_PORT"] == "1234"


class MCPV2HTTPRebindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_token_is_bound_to_the_configured_resource(self):
        from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
        from pydantic import AnyHttpUrl

        resource = "http://127.0.0.1:8765/mcp"
        settings, verifier = local_bearer_auth(HTTP_BEARER_TOKEN, resource)
        self.assertTrue(settings.validate_token_resource)
        request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {HTTP_BEARER_TOKEN}".encode())]})
        backend = BearerAuthBackend(verifier, resource_server_url=settings.resource_server_url)
        self.assertIsNotNone(await backend.authenticate(request))
        other_backend = BearerAuthBackend(verifier, resource_server_url=AnyHttpUrl("http://127.0.0.1:9999/mcp"))
        self.assertIsNone(await other_backend.authenticate(request))

    async def test_http_security_rejects_unapproved_host_and_origin(self):
        settings = gamemaker_mcp_server._http_transport_security("127.0.0.1", 8765)
        middleware = TransportSecurityMiddleware(settings)

        bad_host = Request({"type": "http", "method": "POST", "path": "/mcp", "headers": [(b"host", b"attacker.test")]})
        bad_origin = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [(b"host", b"127.0.0.1:8765"), (b"origin", b"https://attacker.test")],
            }
        )

        host_response = await middleware.validate_request(bad_host)
        origin_response = await middleware.validate_request(bad_origin)

        if host_response is None:
            raise AssertionError("Expected invalid Host to be rejected")
        self.assertEqual(host_response.status_code, 421)
        if origin_response is None:
            raise AssertionError("Expected invalid Origin to be rejected")
        self.assertEqual(origin_response.status_code, 403)


class MCPV2HTTPAuthenticationAndBodyLimitTests(unittest.TestCase):
    def test_http_app_rejects_missing_credentials_and_oversized_bodies(self):
        fixture_project = Path(__file__).parents[1] / "fixtures" / "mcp-conformance"
        key = "GMS_MCP_HTTP_BEARER_TOKEN"
        self.enterContext(patch.dict(os.environ, {"GM_PROJECT_ROOT": str(fixture_project), key: HTTP_BEARER_TOKEN}))
        with (
            patch("mcp.server.mcpserver.MCPServer.run", autospec=True) as run,
            patch.object(gamemaker_mcp_server, "_record_mcp_event"),
        ):
            self.assertEqual(gamemaker_mcp_server.main(["--transport", "streamable-http", "--port", "8765"]), 0)
            self.assertFalse(key in os.environ)
            app = run.call_args.args[0].streamable_http_app(
                streamable_http_path="/mcp",
                stateless_http=True,
                host="127.0.0.1",
                max_request_body_size=gamemaker_mcp_server._HTTP_MAX_REQUEST_BODY_BYTES,
            )

        self.assertIsInstance(run.call_args.args[0], RefusalLoggingMCPServer)
        refusals = io.StringIO()
        with redirect_stderr(refusals), TestClient(app, base_url="http://127.0.0.1:8765") as client:
            authenticated = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "auth-test", "version": "1"},
                    },
                },
                headers={
                    "accept": "application/json, text/event-stream",
                    "authorization": f"Bearer {HTTP_BEARER_TOKEN}",
                },
            )
            unauthenticated = client.post(
                "/mcp",
                content=b"{}",
                headers={"accept": "application/json", "content-type": "application/json"},
            )
            invalid_token = client.post(
                "/mcp",
                content=b"{}",
                headers={
                    "accept": "application/json",
                    "authorization": "Bearer wrong-token",
                    "content-type": "application/json",
                },
            )
            oversized = client.post(
                "/mcp",
                content=b"x" * (gamemaker_mcp_server._HTTP_MAX_REQUEST_BODY_BYTES + 1),
                headers={
                    "accept": "application/json",
                    "authorization": f"Bearer {HTTP_BEARER_TOKEN}",
                    "content-type": "application/json",
                },
            )

        self.assertEqual(authenticated.status_code, 200)
        self.assertIn('"protocolVersion":"2025-11-25"', authenticated.text)
        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(invalid_token.status_code, 401)
        self.assertEqual(oversized.status_code, 413)

        # Each refusal is reported without the token or the request's contents; the second 401
        # inside the same interval is held back and counted rather than written again.
        lines = refusals.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                "gms-mcp server: refused an HTTP request with 401: missing or wrong bearer token.",
                "gms-mcp server: refused an HTTP request with 413: request body over the size limit.",
            ],
        )
        self.assertNotIn(HTTP_BEARER_TOKEN, refusals.getvalue())


class RefusalLogMiddlewareTests(unittest.TestCase):
    def test_reports_refusals_once_per_interval_with_a_count_of_those_held_back(self):
        now = [0.0]

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": scope["status"], "headers": []})
            await send({"type": "http.response.body", "body": b""})

        middleware = RefusalLogMiddleware(app, clock=lambda: now[0])
        sent: list[int] = []

        async def send(message):
            if message["type"] == "http.response.start":
                sent.append(message["status"])

        async def requests(statuses):
            for status in statuses:
                await middleware({"type": "http", "status": status}, None, send)  # type: ignore[arg-type]

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            asyncio.run(requests([200, 401, 401, 401, 421]))
            now[0] = REFUSAL_LOG_INTERVAL_SECONDS
            asyncio.run(requests([401, 200, 204]))

        self.assertEqual(sent, [200, 401, 401, 401, 421, 401, 200, 204])  # responses pass through untouched
        self.assertEqual(
            stderr.getvalue().splitlines(),
            [
                "gms-mcp server: refused an HTTP request with 401: missing or wrong bearer token.",
                "gms-mcp server: refused an HTTP request with 421: Host that is not the configured loopback address.",
                "gms-mcp server: refused an HTTP request with 401: missing or wrong bearer token"
                " (2 more since the last report).",
            ],
        )

    def test_passes_lifespan_and_other_scopes_through_untouched(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            asyncio.run(RefusalLogMiddleware(app)({"type": "lifespan"}, None, None))  # type: ignore[arg-type]
        self.assertEqual(seen, ["lifespan"])
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
