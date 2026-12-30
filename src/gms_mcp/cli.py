from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError, version as package_version


def _package_version() -> str:
    try:
        return package_version("gms-mcp")
    except PackageNotFoundError:
        return "unknown"


def _server_main(argv: list[str] | None = None) -> int:
    from .gamemaker_mcp_server import main as _main

    return int(_main(argv) or 0)


def _init_main(argv: list[str] | None = None) -> int:
    from .install import main as _main

    return int(_main(argv) or 0)


def server() -> None:
    raise SystemExit(_server_main(list(sys.argv[1:])))


def init() -> None:
    raise SystemExit(_init_main())


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _server_main([])
    if args[0] in {"-h", "--help"}:
        print("usage: gms-mcp [server|setup|doctor|init|upgrade] ...")
        print("Run bare `gms-mcp` with no arguments to start the MCP server.")
        return 0
    if args[0] in {"-V", "--version"}:
        print(f"gms-mcp {_package_version()}")
        return 0

    command, rest = args[0], args[1:]
    if command == "server":
        return _server_main(rest)
    if command == "setup":
        from .onboarding import main as setup_main

        return setup_main(rest)
    if command == "doctor":
        from .doctor import main as doctor_main

        return doctor_main(rest)
    if command == "init":
        return _init_main(rest)
    if command == "upgrade":
        from .upgrade import main as upgrade_main

        return upgrade_main(rest)

    print(f"Unknown command: {command}", file=sys.stderr)
    print("Available commands: server, setup, doctor, init, upgrade", file=sys.stderr)
    print("Run bare `gms-mcp` with no arguments to start the MCP server.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
