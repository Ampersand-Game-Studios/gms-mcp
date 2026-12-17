"""Environment shared by server workers, the compiler and the game."""

import os

HTTP_AUTH_ENV_NAME = "GMS_MCP_HTTP_BEARER_TOKEN"


def child_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Exclude the server credential even if an override predates HTTP startup."""
    environment = os.environ.copy()
    environment.update(overrides or {})
    return {key: value for key, value in environment.items() if key.upper() != HTTP_AUTH_ENV_NAME}
