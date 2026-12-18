# Security Policy

## Reporting a vulnerability

Report security vulnerabilities privately through [GitHub Private Vulnerability Reporting](https://github.com/Ampersand-Game-Studios/gms-mcp/security/advisories/new) on `Ampersand-Game-Studios/gms-mcp`.

Do **not** open a public GitHub issue, pull request, or discussion containing exploit details, credentials, or proprietary GameMaker project files.

### What to include
- Affected component (`gms-mcp` MCP server, `gms` CLI, `gms-mcp-init` installer, bundled hooks/skills, or `services/telemetry` Worker) and version (`gms --version`).
- Reproduction steps or proof of concept using a minimal non-proprietary project.
- Potential impact (for example: path-boundary escape, unintended command execution, credential leak, or unauthorized telemetry access).

## Response targets

- **Acknowledgement:** within 3 business days.
- **Initial triage and remediation plan:** within 7 business days.
- **Disclosure:** coordinated disclosure via a GitHub Security Advisory once a fix is published on PyPI (or deployed to the telemetry Worker).

## Supported versions

Security fixes are released for the latest published `gms-mcp` release on PyPI (`main` branch). Older releases are not backported; upgrade with `gms upgrade`.

## Scope and boundaries

In scope:
- Project-root path containment, symlink/hardlink checks, and safe-profile boundaries.
- Command execution safety (`-P` isolation, subprocess argument handling, ResourceTool sandbox).
- Local Streamable HTTP authentication, host/origin checks, and body-size limits.
- Telemetry ingestion validation, rate/budget controls, archive access controls, and package artifact privacy allowlists.

Out of scope:
- Vulnerabilities inside GameMaker, Igor, or third-party AI clients (report those to the respective vendor).
- Intentional file writes performed by an AI assistant when the user configured the `standard` or `full` profile.

## Maintainer incident response

Maintainers follow the [Security incident response runbook](documentation/RELEASING.md#security-incident-response-runbook) for PyPI release yanks, Trusted Publisher revocation, token rotation, Worker rollbacks, and advisory publication.
