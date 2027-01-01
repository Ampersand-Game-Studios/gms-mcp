# GMS-MCP Configuration Guide

GMS-MCP supports per-project configuration for naming conventions and linting rules. This allows different GameMaker projects to have different standards without conflicts.

## Configuration File

Configuration is stored in `.gms-mcp.json` at the root of your GameMaker project (same directory as the `.yyp` file).

### Creating Configuration

When you run `gms-mcp-init`, you'll be prompted to create a configuration file:

```bash
# Interactive setup (will prompt for config creation)
gms-mcp-init

# Non-interactive with defaults
gms-mcp-init --non-interactive --use-defaults

# Skip config file creation
gms-mcp-init --skip-config
```

You can also create the config file manually or by copying the example below.

## Configuration Options

### Full Example

```json
{
  "$schema": "gms-mcp-config-v1",
  "naming": {
    "enabled": true,
    "rules": {
      "object": {
        "prefix": ["o_", "obj_"],
        "pattern": "^(o_|obj_)[a-z0-9_]*$",
        "description": "Objects should start with o_ or obj_ prefix"
      },
      "sprite": {
        "prefix": "spr_",
        "pattern": "^spr_[a-z0-9_]*$",
        "description": "Sprites should start with spr_ prefix"
      },
      "script": {
        "prefix": "",
        "pattern": "^[a-z][a-z0-9_]*$",
        "allow_pascal_constructors": true,
        "description": "Scripts should be snake_case (constructors can be PascalCase)"
      },
      "room": {
        "prefix": ["r_", "rm_", "room_"],
        "pattern": "^(r_|rm_|room_)[a-z0-9_]*$",
        "description": "Rooms should start with r_, rm_ or room_ prefix"
      },
      "font": {
        "prefix": "fnt_",
        "pattern": "^fnt_[a-z0-9_]*$",
        "description": "Fonts should start with fnt_ prefix"
      },
      "shader": {
        "prefix": ["sh_", "shader_"],
        "pattern": "^(sh_|shader_)[a-z0-9_]*$",
        "description": "Shaders should start with sh_ or shader_ prefix"
      },
      "sound": {
        "prefix": ["snd_", "sfx_"],
        "pattern": "^(snd_|sfx_)[a-z0-9_]*$",
        "description": "Sounds should start with snd_ or sfx_ prefix"
      },
      "animcurve": {
        "prefix": ["curve_", "ac_"],
        "pattern": "^(curve_|ac_)[a-z0-9_]*$",
        "description": "Animation curves should start with curve_ or ac_ prefix"
      },
      "path": {
        "prefix": ["pth_", "path_"],
        "pattern": "^(pth_|path_)[a-z0-9_]*$",
        "description": "Paths should start with pth_ or path_ prefix"
      },
      "tileset": {
        "prefix": ["ts_", "tile_"],
        "pattern": "^(ts_|tile_)[a-z0-9_]*$",
        "description": "Tilesets should start with ts_ or tile_ prefix"
      },
      "timeline": {
        "prefix": ["tl_", "timeline_"],
        "pattern": "^(tl_|timeline_)[a-z0-9_]*$",
        "description": "Timelines should start with tl_ or timeline_ prefix"
      },
      "sequence": {
        "prefix": ["seq_", "sequence_"],
        "pattern": "^(seq_|sequence_)[a-z0-9_]*$",
        "description": "Sequences should start with seq_ or sequence_ prefix"
      },
      "note": {
        "prefix": "",
        "pattern": "^[a-zA-Z0-9_\\- ]+$",
        "description": "Notes can contain letters, numbers, underscores, hyphens, and spaces"
      }
    }
  },
  "linting": {
    "block_on_critical_errors": true,
    "require_inherited_event": true
  }
}
```

### Naming Rules

Each asset type can have its own naming rule with:

| Property | Type | Description |
|----------|------|-------------|
| `prefix` | string or string[] | Required prefix(es) for this asset type |
| `pattern` | string | Regex pattern for full name validation |
| `description` | string | Human-readable description for error messages |
| `allow_pascal_constructors` | boolean | (scripts only) Allow PascalCase for constructor scripts |

#### Multiple Prefixes

You can allow multiple prefixes by using an array:

```json
{
  "naming": {
    "rules": {
      "sound": {
        "prefix": ["snd_", "sfx_", "mus_"],
        "pattern": "^(snd_|sfx_|mus_)[a-z0-9_]*$"
      }
    }
  }
}
```

### Disabling Naming Validation

To disable all naming validation:

```json
{
  "naming": {
    "enabled": false
  }
}
```

### Partial Configuration

You only need to include the rules you want to override. Missing rules will use factory defaults:

```json
{
  "naming": {
    "rules": {
      "object": {
        "prefix": "obj_",
        "pattern": "^obj_[a-z0-9_]*$"
      }
    }
  }
}
```

This only changes object naming - sprites, scripts, etc. will still use default prefixes.

## Project Settings

The same `.gms-mcp.json` carries the project's own conventions for builds, tests and verification. Every key is optional.

```json
{
  "verification": { "post_mutation": "off" },
  "build": { "igor_attempts": 30, "max_parallel_builds": 4, "jobs": 4, "runtime_version": "2026.1.1.30" },
  "test": { "timeout_seconds": 120, "prelude_file": null, "script_name": "__agent_test" },
  "conventions": { "allow_root_assets": ["__agent_*"] },
  "live_reload": { "status_file": null }
}
```

Live-reload commands run programs, so a project cannot supply them. They are read only from the user config `~/.gms-mcp/config.json`; a `start`, `stop` or `status` entry in `.gms-mcp.json` is ignored with a warning:

```json
{
  "live_reload": {
    "start": ["gms-fire", "start", "--project", "{project}"],
    "stop": ["gms-fire", "stop", "--project", "{project}"],
    "status": ["gms-fire", "status", "--json", "--project", "{project}"]
  }
}
```

| Key | Default | Meaning |
|-----|---------|---------|
| `verification.post_mutation` | server default (`smart`) | `off`, `smart` or `always`: whether a mutation is followed by a compile. `GMS_MCP_POST_MUTATION_VERIFY` overrides it; an unrecognised value there stops the server at startup, and an unrecognised project value verifies as `smart` with a warning. Large or shared projects use `off` and verify with `gm_snapshot_compile` / `gm_test_run`. |
| `build.igor_attempts` | `10` | Attempts when Igor aborts with `System.AccessViolationException` (snapshot builds). Env: `GMS_MCP_SNAPSHOT_IGOR_ATTEMPTS`. |
| `build.max_parallel_builds` | `4` | Machine-wide Igor build slots. Env: `GMS_MCP_MAX_PARALLEL_BUILDS`. |
| `build.call_wait_seconds` | `20` | How long a `gm_snapshot_compile`, `gm_test_run` or `gm_game_start` call waits for its result. A run that is still going returns `STILL_RUNNING` with its stage and carries on; `gm_build_status` follows it. `0` waits until the run ends. Env: `GMS_MCP_BUILD_CALL_WAIT_SECONDS`. |
| `build.jobs` | `4` | Igor `-j`. |
| `build.runtime` | `VM` | Set to `YYC` for native builds. An explicit runtime takes precedence. Web exports, isolated macOS launches, live sessions and injected tests keep their own compiler requirements. |
| `build.runtime_version` | newest installed | Runtime used by snapshot builds. |
| `test.timeout_seconds` | `120` | Default wait for a test's result line. |
| `test.prelude_file` | built in | Project-relative GML file replacing the built-in test API; it must print the same marker lines. Printing `[TEST_FRAME] <frame>` about once a second is optional: it is what `gm_build_status` shows as `test_frame`. |
| `test.result_marker`, `line_marker`, `started_marker`, `screenshot_prefix`, `runtime_error_patterns` | `[TEST_RESULT]`, `[TEST]`, `[TEST_SAVE_DIR]`, `__agent_shot_`, GameMaker's error banners | How a run log is read. Markers and the prefix are non-empty strings; `runtime_error_patterns` is a list of non-empty literal strings. |
| `conventions.allow_root_assets` | `[]` | Name patterns `gm_project_check` accepts at the project root. |
| `live_reload.start`, `stop`, `status` | unset | User config only. Argument lists (never shell strings) for an external live-reload tool. `{project}` becomes the project directory. |
| `live_reload.status_file` | unset | Project-relative JSON status file; absolute or escaping paths are rejected. |

Values are checked against these types when the configuration is read: numbers must be positive (numeric strings such as `"30"` are accepted), lists must be lists of strings, sections must be objects. A wrong value stops the tool with an error naming the setting and the file. Invalid `naming.rules` patterns are reported when the configuration loads and refuse name validation with a clear error; the configuration is re-read whenever `.gms-mcp.json` or `~/.gms-mcp/config.json` changes.

### Shared locks

Build capacity, commits and mobile packaging cooperate through `mkdir` locks in `~/.gms-mcp/locks` (`build_slot_<n>`, `repo.lock`, `ios_build.lock`). Each lock's owner record is the sibling file `<name>.owner`, replaced atomically; a record older than its lock directory (left behind when a lock was removed by hand) is ignored. `gm_vcs_stage` also holds the project's mutation lock, so staging never interleaves with a project mutation. macOS game sessions use `game_<project hash>.lock` plus `runlabel_<project-and-label hash>.lock`: different canonical project paths can run concurrently; one project's saves and one labelled artifact directory have one writer. Each macOS session copies the installed runner into an owned bundle, assigns `com.gmsmcp.game.p<project hash>`, and ad-hoc signs the copy. Its persistent saves and screenshots live under `~/Library/Application Support/<bundle ID>/`; unique staging children hold the runner, data and debug log. No installed runtime or other game's files are changed.

Leases record the actual game PID and the supervisor PID. Natural game exit archives logs/screenshots and releases leases. If the server exits first, the running game keeps its lease and can be stopped from its persisted command/start identity; a later stop/start recovers artifacts and dead-owner leases. New manual sessions survive server exit. Session authority is stored under `~/.gms-mcp/sessions/<project hash>/current.json`; project-local session files are not read. Stop sessions created by older versions through their original launcher before upgrading. Legacy `gamerun.lock` is reported for existing older servers, but isolated sessions never acquire or remove it. `gm_lock_status` includes dynamic project/label leases. `GMS_MCP_LOCK_DIR` selects a shared coordination directory; do not change it to bypass an active project lease. Linux/Windows snapshot execution remains unsupported; native parallel runtime verification currently covers macOS only.

Isolated macOS runs (`gm_run`, `gm_game_start`, and `gm_test_run`) require `runtime="VM"`. YYC data requires its own linked native executable and is rejected by this run path. Compile-only YYC requests require a successful native application package, not merely a game-data archive. `test.script_name` must be a single GameMaker identifier. `test.screenshot_prefix` must be a nonempty literal filename prefix without separators or wildcard characters; screenshot collection ignores symlinks.

### Other environment variables

| Variable | Meaning |
|----------|---------|
| `GMS_MCP_STRICT_PROJECT_VALIDATION=1` | Any validation error blocks a mutation, including errors that predate it. |
| `GMS_MCP_SNAPSHOT_WORK_DIR` | Private directory for snapshots, Igor cache and output (default: `~/.gms-mcp/snapshots`). |
| `GMS_MCP_BRIDGE_PORT` | Set by the server in the game's environment for live sessions; a game endpoint connects to it. |
| `GMS_MCP_PROJECT_LOCK_TIMEOUT_SECONDS` | How long a mutation (or `gm_vcs_stage`) waits for another one on the same project before failing with the holder's details (default `600`). |
| `GMS_MCP_DETECT_GAMEMAKER_IDE=0` | Skip the check at the start of each mutation for a running GameMaker IDE (macOS, Windows and Linux). When the IDE is running, the transaction result carries a `gamemaker_ide` record and a warning. |
| `GMS_MCP_BLOCK_WHEN_IDE_OPEN=1` | Refuse a mutation instead of warning when the GameMaker IDE has this project open. Off by default. |
| `GMS_MCP_DISABLE_UPDATE_CHECK=1` | Never contact PyPI or GitHub for update checks; doctor and update status report the last cached result or "unknown". |

The built-in `agent_test_step` callback uses a global time source: it runs after Begin Step
and before Step, not after player movement or End Step. Check completed movement on the next
callback against target state retained from the preceding callback. Simulated input must
span real frames; custom transform systems may need their explicit update before isolated checks.
If End Step clears an input field, assert its documented previous-frame sample instead of
the cleared field. Place collision fixtures from the sprite's actual origin and mask bounds,
not an assumed centered origin or nominal sprite width/height.

`GMS_MCP_SNAPSHOT_WORK_DIR` moves the snapshot and compiler cache, but labelled logs still
publish to the project's `.gms_mcp/runs/` directory. If publication fails (for example ENOSPC),
the tool reports the retained compiler-log path and preserves that work directory for recovery.
Saved results there omit host paths, and the first write to `.gms_mcp/` creates `.gms_mcp/.gitignore`
so the folder is never committed. A server runs at most 8 background builds and runs at once
(waiting ones included; more return `AT_CAPACITY`) and keeps the 16 latest finished results in memory.

## Configuration Resolution Order

Configuration is loaded in this order, with later sources overriding earlier ones:

1. **Factory Defaults** - Built into gms-mcp
2. **Global Config** - `~/.gms-mcp/config.json` (user-wide defaults)
3. **Project Config** - `.gms-mcp.json` in project root (takes precedence)

This allows you to:
- Set organization-wide defaults in the global config
- Override specific rules per-project

## Common Customizations

### Using Uppercase Prefixes

```json
{
  "naming": {
    "rules": {
      "object": {
        "prefix": "OBJ_",
        "pattern": "^OBJ_[A-Z0-9_]*$",
        "description": "Objects should use OBJ_ prefix with UPPERCASE"
      }
    }
  }
}
```

### Allowing No Prefix

```json
{
  "naming": {
    "rules": {
      "object": {
        "prefix": "",
        "pattern": "^[a-zA-Z][a-zA-Z0-9_]*$",
        "description": "Objects can use any valid identifier"
      }
    }
  }
}
```

### Project-Specific Migration

If you're adopting naming conventions on an existing project, you can initially disable validation:

```json
{
  "naming": {
    "enabled": false
  }
}
```

Then gradually enable it and fix violations as you refactor assets.

## Validation

The linter uses your configuration when checking naming conventions:

```bash
gms maintenance lint
```

Invalid names will be reported as warnings with the configured description message.

## Global Configuration

You can set user-wide defaults by creating `~/.gms-mcp/config.json`:

```json
{
  "naming": {
    "rules": {
      "object": {
        "prefix": "obj_",
        "pattern": "^obj_[a-z0-9_]*$"
      }
    }
  }
}
```

This applies to all projects that don't have their own `.gms-mcp.json` override.

## MCP Server Runtime

The generated client configurations use the default `stdio` transport. This is the recommended mode for Cursor, Codex, Claude Code, VS Code, and other desktop MCP clients because the client starts and owns one server process for the selected project.

```bash
gms-mcp server
```

The explicit equivalent is:

```bash
gms-mcp server --transport stdio
```

### Local Streamable HTTP

Use Streamable HTTP only when a local MCP client needs to connect to an already-running server:

```bash
export GMS_MCP_HTTP_BEARER_TOKEN="$(openssl rand -hex 32)"

gms-mcp server \
  --transport streamable-http \
  --host 127.0.0.1 \
  --port 8000 \
  --path /mcp
```

| Option | Default | Constraint |
|---|---|---|
| `--transport` | `stdio` | `stdio` or `streamable-http` |
| `--host` | `127.0.0.1` | HTTP accepts only `localhost` or a loopback IP address |
| `--port` | `8000` | Integer from 1 through 65535 |
| `--path` | `/mcp` | Absolute URL path with no whitespace |

Streamable HTTP is stateless, bearer-authenticated, and local-only. Before startup, set `GMS_MCP_HTTP_BEARER_TOKEN` to a secret containing 32–4096 ASCII bearer-token characters; `openssl rand -hex 32` produces a suitable value. The server fails before binding when the token is absent or invalid. Configure the client to send the same value as `Authorization: Bearer <token>`. Keep the token out of command-line arguments, logs, and committed configuration. The server removes the variable from its own environment at startup, so no child process (CLI helpers, Igor, the game) inherits it.

The server must not be exposed through `0.0.0.0`, a LAN address, a public interface, or a reverse proxy. It enables DNS-rebinding protection, accepts only the configured loopback Host and Origin values, validates `Mcp-Param-*` routing headers through the MCP SDK, and returns HTTP `413` before JSON parsing when a request body exceeds 1 MiB. Each refused request (`401`, `403`, `413` or `421`) is reported as one line on the server's stderr, naming the status and the rule it broke but never the token or the request; repeats of the same status within 10 seconds are counted into the next line.

The HTTP endpoint for the example above is `http://127.0.0.1:8000/mcp`. Starting the server does not update client configuration automatically; configure that URL only in clients that support Streamable HTTP.

### Project and Tool Profile

Transport selection does not change project access. Pin each server process to one GameMaker project with `GM_PROJECT_ROOT`, and select optional tool domains with `GMS_MCP_TOOLSETS`:

```bash
GM_PROJECT_ROOT=/absolute/path/to/project \
GMS_MCP_TOOLSETS=all \
gms-mcp server
```

Use `GMS_MCP_TOOLSETS=assets,events,rooms` for selected optional domains. The default curated core profile remains active when the variable is omitted. `gm_capabilities` reports the effective profile and available domains.

### Visual editing

Set `GMS_MCP_TOOLSETS=core,rooms,assets,changes` in an editing session and reconnect. Call `gm_room_preview` with `room_name` for a PNG and structured dimensions, counts, active views and warnings. It runs offline without building, running game code or saving a file. The connected client receives the artwork. Use `max_size` (64–2048, default 1280) to cap the longer side. Large PNGs shrink further to fit the inline response.

The preview composites visible background, tile, instance and sprite asset layers by depth. Cyan boxes show saved camera positions. Set `show_cameras=false` to hide them or `show_masks=true` to draw each sprite's bounding box in amber and origin in pink. Crosses mark missing sprite assignments. This is a static layout check. Runtime movement, Draw events, animation, inherited room content, separate object masks and effects can change the result in game.

Use `gm_room_instance_list` for placement IDs. In a project with room `r_level`, player object `o_player` and sprite `spr_player`, replace the sample ID and send this batch to `gm_change_preview`.

```json
{
  "preview_room": "r_level",
  "steps": [
    {"tool": "gm_room_instance_modify", "arguments": {"room_name": "r_level", "instance_id": "inst_1234ABCD", "x": 96, "y": 72, "scale_x": -1, "scale_y": 1, "rotation": 15}},
    {"tool": "gm_room_camera_set", "arguments": {"room_name": "r_level", "index": 0, "enabled": true, "visible": true, "camera": [0, 0, 320, 180], "viewport": [0, 0, 640, 360], "follow": "o_player"}},
    {"tool": "gm_sprite_origin_set", "arguments": {"sprite_name": "spr_player", "origin": "middle_center"}},
    {"tool": "gm_sprite_mask_set", "arguments": {"sprite_name": "spr_player", "mode": "automatic", "tolerance": 0}}
  ]
}
```

Review the staged PNG and file diffs, then use the returned `change_id` with `gm_change_apply`, `gm_change_undo` or `gm_change_redo`. Changes to the frame images behind an automatic mask or artwork used by a staged preview can block apply or redo. Preview again after a conflict. Each tool also supports direct calls with `dry_run=true` by default. Set it to false to write.

- **Rooms** — `gm_room_instance_modify` preserves IDs, creation order, creation code and omitted fields. Use room pixels and degrees. Negative scales mirror around the sprite origin.
- **Cameras** — `enabled` controls all views. `visible` switches the selected slot (0–7) on or off. Camera and viewport take `[x, y, width, height]` in room and display pixels respectively. Pass an empty `follow` string to stop following. Optional `border` and `speed` pairs use horizontal then vertical values. A speed of -1 snaps to the target.
- **Sprites** — origins combine `top`, `middle` or `bottom` with `left`, `center` or `right`, or use `custom` with integer `x` and `y`. Automatic bounds include pixels above the alpha tolerance (0–255) across all frames. Use `full` for the entire sprite or `manual` with inclusive `bounds` of `[left, top, right, bottom]`. The mask shape and image files stay unchanged. Sprite edits affect every use of that resource.

### GML tools

Set `GMS_MCP_TOOLSETS=core,gml,changes` in an editing session and reconnect. The default core toolset still supports symbol lookup. Use project-relative paths with forward slashes.

- `gm_gml_read_function` takes `function_name`. Add `file_path` and the 1-based declaration `line` to resolve ambiguity. The result includes exact source, parameters, line range and a SHA-256 hash.
- `gm_gml_call_graph` accepts a function name or event path in `symbol_name`. Set `direction` to `callers`, `callees` or `both` and `depth` to 1–8. Each edge includes its source location and resolution.
- `gm_gml_analyze` flags possibly unused functions, duplicates, unresolved calls, missing arguments, unknown enum values and delimiter problems. An optional `file_path` filters findings while retaining project context. Both queries page with `offset`, `limit` (1–500) and `next_offset`.
- `gm_gml_edit_function` takes `action` and `function_name`. For `insert`, give an existing `file_path` to append to. For `insert` or `replace`, supply one complete named declaration as `code`. For `remove`, omit code. Supply the read hash as `expected_sha256` on replace or remove to reject stale edits.
- `gm_gml_rename_symbol` accepts an unambiguous script function, constructor, enum, `Enum.Member`, macro or declared `globalvar`. Use a bare identifier for `new_name`. Asset names stay unchanged. Use `gm_workflow_rename` for assets.

Both edits return diffs by default. For a direct write, set `dry_run=false`. For a reversible batch, send this example to `gm_change_preview` and follow the apply and undo steps below.

```json
{
  "steps": [
    {"tool": "gm_gml_rename_symbol", "arguments": {"symbol_name": "calc_points", "new_name": "award_points"}},
    {"tool": "gm_gml_edit_function", "arguments": {"action": "replace", "function_name": "award_points", "code": "function award_points(_n) { return _n + 2; }"}}
  ]
}
```

The tools scan UTF-8 GML in scripts, objects, rooms, extensions and the project root. Extension edits are refused. Renaming leaves comments, string literals, unrelated member names and shadowing locals alone. Ambiguous targets, conflicting uses and matching names in interpolated strings can block a rename. History also checks for changed files mentioning the affected names outside the original edit.

Static analysis covers direct calls. Dynamic dispatch, strings, member calls and runtime binding can hide references. The built-in list is incomplete. Check the diffs and compile the game before relying on a refactor.

### Reversible edits

Set `GMS_MCP_TOOLSETS=core,assets,events,rooms,changes` and restart the server. The optional `changes` tools use the session’s existing permissions. Read-only sessions cannot enable them. Call `gm_change_tools` with a search term such as `room` or an exact tool name such as `gm_room_instance_add` for its arguments. Only listed project edits can be batched. Builds, Git operations, maintenance and live commands stay separate.

For a game with a room named `r_mcp_smoke`, pass this input to `gm_change_preview`.

```json
{
  "steps": [
    {"tool": "gm_create_object", "arguments": {"name": "o_demo"}},
    {"tool": "gm_event_add", "arguments": {"object": "o_demo", "event": "step", "template": "var _speed = 1;"}},
    {"tool": "gm_room_instance_add", "arguments": {"room_name": "r_mcp_smoke", "object_name": "o_demo", "x": 32, "y": 32}}
  ]
}
```

1. Review the created, modified and deleted paths. Text diffs share a 32,000-character budget. Large diffs may be marked `truncated`. Binary entries carry before and after hashes. Diffs can include source code visible to the connected client.
2. Pass the returned `change_id` to `gm_change_apply` to write the exact previewed versions under one project lock. The normal validation, destructive edit and compile policies apply. A failed transaction rolls back the batch. If a file changed, inspect `conflicts` and preview again.
3. Use `gm_change_history` to find an applied change ID for `gm_change_undo` or an undone ID for `gm_change_redo`. A conflict leaves later work untouched. Resolve that edit separately before retrying. Keep the same project path and enable the original tools when reconnecting.

A preview accepts 1–32 ordered steps. Omit `project_root`, `prefer_cli` and `dry_run` inside steps. The server runs them on a temporary project copy and removes it afterwards. Image inputs must be project-relative. Keep enough space for a copy of the game.

While enabled, history also records supported individual MCP edits. Previews and history each have a per-project limit of 20 records and 64 MiB of encoded data. The oldest records expire first. Oversized changes are refused. File contents live under `~/.gms-mcp/changes/` in the server user's private home directory. The Git-ignored `.gms_mcp/edit_history.json` in the game contains IDs and undo states only. Moving the project, clearing the private data or switching machines can make entries unavailable. Keep regular backups.

### MCP SDK v2 Capability Negotiation

The server supports the modern MCP `2026-07-28` protocol and the legacy `2025-11-25` mode. The base tool surface remains available in both modes. Modern clients can additionally negotiate cache hints, structured tool errors, resource subscriptions, RFC6570 resource templates, MCP Apps metadata, and Resolve/input-required workflows.

Unsupported optional features degrade to their documented base result where possible. For example, `gm_project_dashboard` still returns text and structured data without MCP Apps rendering. Resolve-dependent exceptional mutations cannot silently bypass a missing input capability; they remain cancelled or unresolved rather than forcing a write.

## Prefabs Support

Projects that use GameMaker prefabs (indicated by `ForcedPrefabProjectReferences` in the `.yyp` file) require the prefabs library path to be specified when running or compiling via Igor.

### Automatic Detection

GMS-MCP automatically detects the prefabs library location:

- **Windows**: `C:/ProgramData/GameMakerStudio2/Prefabs`
- **macOS**: `/Users/Shared/GameMakerStudio2/Prefabs`, `/Library/Application Support/GameMakerStudio2/Prefabs`, or `~/Library/Application Support/GameMakerStudio2/Prefabs`
- **Linux**: `~/.config/GameMakerStudio2/Prefabs` or `/opt/GameMakerStudio2/Prefabs`

### Custom Prefabs Path

If your prefabs are stored in a custom location, set the `GMS_PREFABS_PATH` environment variable:

```bash
# Windows (PowerShell)
$env:GMS_PREFABS_PATH = "D:\GameMaker\Prefabs"

# Windows (Command Prompt)
set GMS_PREFABS_PATH=D:\GameMaker\Prefabs

# macOS/Linux
export GMS_PREFABS_PATH="/custom/path/to/Prefabs"
```

### How It Works

When running or compiling a project, GMS-MCP will:

1. Check if `GMS_PREFABS_PATH` environment variable is set and the path exists
2. If not, check the default platform-specific locations
3. If a valid prefabs path is found, add the `--pf` flag to Igor commands

This ensures projects with prefab dependencies compile and run correctly via MCP.

### Process diagnostics and local runtime trust

Debug and bootstrap host logging are disabled by default. Set `GMS_MCP_DEBUG_LOG=1` explicitly to enable private, rotating debug logs; read-only mode still suppresses them. Persisted CLI stdout/stderr logs redact secrets and host paths. Oversized output lines are omitted from diagnostic logs while bounded command output remains available.

Runtime discovery scans only known GameMaker cache families. GameMaker's default caches are trusted the way the IDE trusts them, because the IDE runs Igor from the same folders: symlinks, reparse points and unexpected file types are still rejected, including folders above the cache other than root-owned system aliases such as macOS `/var`, and when other accounts can modify the cache, discovery, `gm_runtime_verify` and doctor report a warning instead of refusing the runtime. Every other location, including `GMS_MCP_RUNTIME_ROOT`, must pass the following checks. On POSIX, runtime directories and executable components must belong to the current user or root and must not be group/other-writable. Every ancestor must also have trusted ownership; writable shared ancestors require the sticky bit so another account cannot replace a trusted child. Unsafe caches are rejected without changing their permissions. To remove the shared-cache warning, restrict the cache to your account or install runtimes in an owner-controlled cache and select it with `GMS_MCP_RUNTIME_ROOT`. Skipped runtimes appear in discovery diagnostics. Exact recorded project versions take precedence over newer runtimes. Windows rejects symlinks and reparse points and verifies native owner SIDs and access-control lists on runtime components and their ancestors. Grants allowing another account to replace or modify a runtime are rejected. Private build and lock directories also reject access to their contents by other accounts; on Windows they are created with a protected access list that admits only the current user, SYSTEM and Administrators, because Windows ignores POSIX directory modes. Security descriptor lookup failures fail closed; POSIX mode bits are not used as Windows ACL evidence.

Build/cache/temp directories now live below `~/.gms-mcp/build` with private permissions. Unsafe existing directories fail closed. Launching package output requires a successful build and a newly produced or updated executable.
