# GMS MCP Voice Guide

This guide defines how GMS MCP's words should sound across documentation, CLI help, error messages, MCP tool descriptions, prompts, and UI copy. Follow it whether you are a human contributor or an AI assistant writing on behalf of the project.

## Who we write for

1. **GameMaker developers** using an AI assistant or the `gms` CLI to inspect, edit, build, and test a real `.yyp` project.
2. **AI agents** reading MCP tool descriptions, parameter schemas, and structured error responses to choose the right call and recover from mistakes.
3. **Maintainers and contributors** running releases, tests, and telemetry operations.

## Voice principles

- **Direct and plain.** State what a command, tool, or setting does in short sentences. Skip filler, throat-clearing, and marketing adjectives.
- **Concrete over vague.** Name the exact command, file path, profile, or flag. Tell the reader what happened and what to do next.
- **Honest about boundaries.** State what is read-only, what writes files, what requires a GameMaker runtime or licence, and what is not supported (for example, the bridge is not GML hot reload).
- **Consistent names.** Use the canonical terms in [TERM_LIST.md](TERM_LIST.md).
- **Calm under errors.** Explain the cause in one line and give the recovery step. Never dump a raw traceback unless `GMS_DEBUG=1` is set.

## Rules by surface

### README and guides
- Lead with what the developer gets and how to verify it worked.
- Distinguish local configuration checks from live MCP connections.
- Keep examples runnable as written against a fresh project.

### CLI help and errors
- One-line summary per command; state whether it previews (`--dry-run`) or writes.
- Error messages state what was rejected and a concrete fix in one sentence.
- Keep text output and `--json` output aligned on versions, exit codes, and error messages.

### MCP tool descriptions and prompts
- Write for both a human scanning a tool list and a model deciding whether to call it.
- State prerequisites (project root, profile, bridge setup, dry-run default) explicitly.
- Keep parameter descriptions crisp; avoid repeating the tool name or adding conversational padding.

### UI surfaces (Project dashboard and menu bar app)
- Let layout carry meaning; leave out taglines and helper sentences that repeat the obvious.
- Use plain singular/plural labels (`1 Object`, `3 Objects`) and concise status words (`Unavailable`, `Showing cached data`).

## In voice vs out of voice

| Surface | In voice | Out of voice |
| --- | --- | --- |
| Product summary | Give your AI assistant tools to understand, edit, build, and interact with your GameMaker game. | Supercharge your GameMaker workflow with next-generation AI-powered magic! |
| Boundary note | The bridge is not a GML hot-reload system, and GMS MCP does not synchronize with the GameMaker IDE. | Seamlessly integrates with your entire GameMaker ecosystem. |
| Validation error | Invalid asset name 'if'. 'if' is a reserved GML keyword and cannot be used as an asset name. | Error: Operation failed due to invalid input parameters. Please check your input and try again. |
| Dry-run notice | Destructive MCP tools preview by default; pass `dry_run=false` to apply. | Don't worry—our smart safety layer has got your back! |
| Version output | `gms 0.0.42` | `GMS Tools 2.0 (Legacy CLI Edition)` |
| Privacy notice | Usage telemetry is off by default. Check or disable it with `gms telemetry status` or `gms telemetry disable`. | We value your privacy and may collect anonymous analytics to enhance your experience. |
