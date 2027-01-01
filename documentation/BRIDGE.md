## TCP Bridge (MCP Bridge) - Live Game Logging and Commands

## Autonomous playtesting

Enable the `bridge` toolset and build access on a macOS host with a GameMaker VM runtime. `gm_playtest` builds and runs a throwaway copy using the same runner as `gm_test_run`. You can start with a project that has no bridge assets installed. Stop other running sessions for that project first.

### Write a scenario

For example, to check whether a player moves right and stops, pass this input to `gm_playtest`. Adjust the object name and expected positions to match your game.

```json
{
  "label": "move_right",
  "steps": [
    {
      "frames": 12,
      "held": ["vk_right"],
      "checks": [{"object_name": "o_player", "variable": "x", "op": ">=", "expected": 80}]
    },
    {
      "frames": 4,
      "checks": [{"object_name": "o_player", "variable": "speed", "expected": 0}]
    }
  ],
  "capture_every": 2
}
```

Each step supplies a complete input state. Omitted buttons are released, the pointer defaults to room coordinates (0, 0) and axes return to zero. Keeping a button held across adjacent steps produces a single press. Checks run at the next test callback after the last frame of the step, after Begin Step and before new Step input. For a global, omit `object_name`. Use `variable="room"` without an object to check the current room name. With several matching instances, `index` selects one in active instance order, starting at zero. Missing instances or fields fail the check. Use scalar values with `==`, `!=`, `<`, `<=`, `>` or `>=`. Strings and booleans support equality and inequality.

| Input | Supported values |
| --- | --- |
| Keyboard in `held` | A–Z, 0–9, `vk_left`, `vk_right`, `vk_up`, `vk_down`, `vk_space`, `vk_enter`, `vk_shift`, `vk_control`, `vk_escape`, `vk_tab`, `vk_alt` |
| Mouse | `mouse_x`, `mouse_y` and `mb_left`, `mb_right`, `mb_middle` in `held` |
| Gamepad 0 in `held` | `gp_face1` through `gp_face4`, `gp_shoulderl`, `gp_shoulderr`, `gp_start`, `gp_padu`, `gp_padd`, `gp_padl`, `gp_padr` |
| Gamepad sticks | `"axes": {"gp_axislh": 0.5, "gp_axislv": -1}`. Each axis ranges from -1 to 1. The right stick uses `gp_axisrh` and `gp_axisrv`. |

### Record and replay

Call `gm_playtest(label="jump", record_frames=180)` to capture a playthrough. Give the game window focus within 300 game frames. Recording samples only the focused game's arrow keys, space, enter, shift, control, mouse position and buttons, and the supported buttons and sticks on gamepad 0. It stops on focus loss. Any neutral frames before focus are preserved for replay. Recordings, test logs, expected and actual values and images stay under the project's ignored `.gms_mcp/runs/<label>/` directory. Keep these files private. The MCP client receives the results and paths.

After changing your code, call `gm_playtest(replay_label="jump", label="jump_after", final_checks=[{"variable":"room","expected":"r_finish"}])`. This rebuilds the current game and replays the saved inputs, including the original checks. A new label preserves the earlier evidence. Scripted runs also save `scenario.json`, even when a check fails. A replay repeats game inputs. A game's saves, randomness, network state or timing can still affect the outcome.

- Choose exactly one of `steps`, `record_frames` or `replay_label`. Allow up to 600 input frames, 16 checks per step and 100 per run. Use `final_checks` to add assertions to the last step of a scripted run or replay.
- Set `capture_every` to a frame interval giving 1–60 screenshots. The result includes PNG paths and a WebP clip up to 640 × 360 at the game's initial target speed divided by the interval. Zero disables capture.
- `TEST_PASSED` requires completed checks. `PLAYBACK_COMPLETE` indicates playback without assertions. Inspect `failed_checks` for the frame, target, expected and observed values. Missing completion or capture evidence prevents a successful verdict.
- Follow `STILL_RUNNING` with `gm_build_status(label=...)`. Cancel with `gm_build_stop`. The default game timeout is 120 seconds.

### Input scope

The temporary copy redirects direct GML polling calls in object, script, room and timeline files. This covers keyboard and mouse checks (including pressed and released), room mouse coordinates, primary device mouse checks, and a single virtual gamepad with digital buttons and analogue sticks. Check `snapshot.input_sites` to see how many references were redirected. Use Step-based polling. Native key or mouse events, extensions, indirect function references, GUI coordinate conversions, text entry and code embedded in resource metadata are outside the simulation. No desktop input is sent.

## Live debugging

Enable the `bridge` toolset. On macOS with a VM runtime, call `gm_game_start(debug=true)`. This builds a temporary copy with a bridge in the starting room and timers around Step and Draw events. An existing generated bridge is refreshed in the copy. Edited bridge assets cause a refusal. The original project is unchanged. For `STILL_RUNNING`, follow `gm_build_status(label="live")` until the game connects.

Once connected, try these calls in the same MCP session, substituting your own names and the ID returned by the first call.

| Call | What to look for |
| --- | --- |
| `gm_game_instances(object_name="o_player")` | Active instances, IDs, coordinates and depth. Follow `next_offset` with `offset` for another page of up to 100. The game keeps running between pages. |
| `gm_game_instances(instance_id=100000)` | Up to 256 variable names on one instance. |
| `gm_game_watch(instance_id=100000, variables=["x", "health"], samples=5, interval_frames=3)` | Values at relative frames 0, 3, 6, 9 and 12. An inactive or destroyed target ends the request with an error. |
| `gm_game_watch(variables=["score"])` | The global `score`, with no `global.` prefix. Only request values you can share with the client. |
| `gm_game_profile(frames=120)` | Mean, 95th percentile and worst frame intervals, frames over the target budget, and events ranked by total elapsed time. |
| `gm_game_stop()` | Stop the temporary game and release the session. |

A watch accepts 1–8 distinct identifiers, 1–60 samples and up to 300 frames including gaps. Missing variables report `undefined`. Arrays and structs return their type only. Strings are capped at 128 characters. Only one watch or profile can collect samples at a time. Sampling needs an unpaused game.

A profile covers 1–300 frames. Frame intervals include pacing and scheduling jitter. Small budget overruns alone do not identify a slow event. Check `hotspots` for expensive calls or a high call count. Totals include nested work and timing overhead. Events that exit or return early skip the closing timer. GPU work is outside these timings. The result lists up to 20 events, with `partial` set if any rows were omitted or the collector reached its 512-key capacity.

A working-tree game launched with `gm_run(background=true, enable_bridge=true)` supports instance inspection, watches and frame timing with the updated installed bridge. It has no injected event timers. Stop it with `gm_run_stop`. Older endpoints must advertise `debug_instances`, `debug_watch` and `debug_profile` for the corresponding tools to work. Update generated assets with `gm_bridge_install` and rebuild before retrying.

## Working-tree bridge checklist

Before running a game with the bridge, verify ALL of the following:

- [ ] **STOP any running games FIRST**: Run `gm_run_stop()` before starting a new game. Only ONE game can connect to the bridge at a time (one active game per project).
- [ ] **Correct project_root**: Run `gm_project_info()` first to confirm the `.yyp` location
- [ ] **Bridge installed**: Run `gm_bridge_install()` if not already installed
- [ ] **Bridge instance in room**: Use `gm_room_instance_add()` to add `__mcp_bridge` to your startup room
- [ ] **instanceCreationOrder populated**: The room's `.yy` file MUST have the instance in `instanceCreationOrder[]` (not just in `layers[].instances[]`)
- [ ] **Startup room is correct**: Check `RoomOrderNodes` in the `.yyp` - the first room listed is the startup room
- [ ] **Use `__mcp_log()` not `show_debug_message()`**: Only `__mcp_log()` sends messages to the bridge

**Typical workflow**:
```
1. gm_run_stop()                                         # STOP any running games first
2. gm_project_info(project_root="gamemaker")             # Verify project
4. gm_bridge_install(project_root="gamemaker")           # Install bridge (once)
5. gm_room_instance_add(..., "__mcp_bridge", ...)        # Add to startup room (once)
6. [Verify instanceCreationOrder in room .yy file]       # CRITICAL - see troubleshooting
7. gm_run(background=true, enable_bridge=true)           # Run game
8. [Wait 3-5 seconds for connection]
9. gm_bridge_status() -> game_connected: true            # Verify connection
10. gm_run_command("ping") -> "pong"                     # Test commands
11. gm_run_command("spawn MyObject 100 100")             # Spawn objects
12. gm_run_logs(lines=50)                                # Read logs
13. gm_run_stop()                                        # Stop game
```

---

This document is the source of truth for the optional TCP bridge used by `gms-mcp`.
It enables bidirectional communication between:

- The MCP server (Python) running in your editor (Cursor or another MCP client)
- A running GameMaker game (GML client code inside the project)

The bridge is designed to be:

- Opt-in: without a valid launch port and non-empty session token, the installed bridge stays inert and opens no socket. Builds launched outside gms-mcp run normally. Uninstall bridge assets before release anyway; `gm_bridge_status` warns while they are installed.
- Local-only: the server listens on `127.0.0.1` and the game connects out to it.
- Low footprint: assets are prefixed with `__mcp_` for easy identification/removal.
- Safe-by-default: bridge install/uninstall use backup/rollback for `.yyp` edits.

## Common Agent Mistakes

These are common mistakes agents make when setting up or troubleshooting the bridge. **Read this section carefully before debugging.**

### 1. Running multiple games simultaneously

**Mistake**: Starting a new game without stopping the previous one.

**Why it fails**: Each project has one active game connection. Separate projects use independent ephemeral ports.

**Symptoms**:
- `game_connected: false` even though bridge is installed and in room
- No errors shown - the connection just silently fails

**Fix**: Always run `gm_run_stop()` BEFORE starting a new game.

### 2. Weakening the Windows filesystem sandbox

TCP loopback networking does not require disabling the filesystem sandbox. Keep
`option_windows_disable_sandbox` at its normal setting. If you previously disabled it
for access to screenshot paths outside the game's save directory, that setting ships
in builds: revert it before release. The live-session screenshot workflow uses the
session save directory.

### 3. Repeatedly recompiling when connection fails

**Mistake**: Re-running `gm_run()` over and over hoping it will fix connection issues.

**Why it fails**: If the connection setup is wrong (missing credentials or missing instance), recompiling won't help.

**Better approach**:
1. Stop the game
2. Run through the checklist systematically
3. Verify each prerequisite before running again

### 4. Not testing on a known-working project first

**Mistake**: When debugging bridge issues in a complex project, continuing to debug there instead of testing the bridge on a known-working project.

**Why it helps to test elsewhere**: If the bridge works on the MCP sample project but not on your project, the issue is project-specific. If it doesn't work on either, the issue is with your environment or MCP setup.

**Better approach**: If stuck, test on the `gms-mcp/gamemaker` sample project first to isolate the problem.

### 5. Editing files while GameMaker IDE has them open

**Mistake**: Using file editing tools while the GameMaker IDE has the project open.

**Why it fails**: The IDE may overwrite your changes or cause file conflicts.

**Better approach**: Close the GameMaker IDE before making automated edits to `.yy` or `.gml` files, or use the IDE to make the changes directly.

## Key concepts (read this first)

### 1) `project_root` must point at the folder containing the `.yyp`

All bridge tools accept `project_root`.
It must be the directory that contains the `.yyp` file (not necessarily your repo root).

In this repo's sample project, the `.yyp` is `gamemaker/BLANK GAME.yyp`, so the correct `project_root` is `gamemaker`.

If you pass the wrong `project_root`, you will see:

- `No .yyp file found ...` during install/status, or
- A running game that you cannot query logs from (because you started the bridge server for a different root).

Recommendation:

- Always run `gm_project_info(project_root=...)` first, then reuse that same `project_root` consistently for:
  - `gm_bridge_install`, `gm_bridge_status`, `gm_run`, `gm_run_command`, `gm_run_logs`, `gm_run_stop`

### 2) Installing the bridge does NOT automatically connect it

`gm_bridge_install` installs assets and registers them in the `.yyp`, but it does not place an instance into any room.

To actually connect, an instance of `__mcp_bridge` must be created at runtime (typically by placing it into your startup room).

### 3) `gm_run_logs` only shows logs sent via `__mcp_log(...)`

The bridge does not "scrape" GameMaker's debug console.
Only messages sent over TCP are visible to the MCP server, and the official way to send a log is:

- `__mcp_log("your message")`

If your game code only calls `show_debug_message(...)`, you will see the message in the IDE, but not in `gm_run_logs`.

### 4) Restart rules

- If you change Python bridge code (`src/gms_helpers/bridge_server.py`, etc): restart MCP (Cursor "Reload Window" or restart the MCP server).
- If you change GML (`.gml`) assets: restart the game (re-run via `gm_run`).

## What the bridge installs (project footprint)

Bridge installation adds:

- Folder asset: `folders/__mcp.yy`
- Script asset: `scripts/__mcp_log/__mcp_log.yy` and `scripts/__mcp_log/__mcp_log.gml`
- Object asset: `objects/__mcp_bridge/__mcp_bridge.yy` and event code:
  - `objects/__mcp_bridge/Create_0.gml`
  - `objects/__mcp_bridge/Step_0.gml`
  - `objects/__mcp_bridge/Other_68.gml` (Async Networking)
  - `objects/__mcp_bridge/Destroy_0.gml`

Bridge installation also updates the project `.yyp`:

- Adds an entry to `Folders`
- Adds resource entries for the folder, script, and object

It does NOT add room instances automatically.

Every generated `.gml` file ends with a `// gms-mcp generated asset sha256:<digest>` line. If a bridge file was edited (for example to add a command), extra files were added to the bridge folders, or the assets were written by an older gms-mcp without that line, `gm_bridge_install` (reinstall) and `gm_bridge_uninstall` refuse and list `modified_files`. Keep a copy of your changes, then pass `force=true` to replace or remove them. Uninstall also removes whatever parts a partial install left behind and reports them.

## End-to-end workflow (agent runbook)

This is the recommended, repeatable sequence for running a game and interacting with it.

### Step 0: Stop any running games and verify project

Run:

- `gm_run_stop(project_root=...)` - Even if you think nothing is running
- `gm_project_info(project_root=...)` - Verify project location

Use the returned `.yyp` directory as `project_root` for everything below.

### Step 1: Install the bridge (one-time per project)

- `gm_bridge_install(project_root=...)`
- `gm_bridge_status(project_root=...)` should report `installed: true`

If you see `[ERROR] No .yyp file found ...`, your `project_root` is wrong.

### Step 2: Ensure `__mcp_bridge` is instantiated (required for connection)

Option A (recommended): Place an instance into your startup room.

- Find a room and instance layer:
  - `gm_room_ops_list(project_root=...)`
  - `gm_room_layer_list(room_name="<room>", project_root=...)`
- Add an instance (any position is fine; the object is `visible=false` by default):
  - `gm_room_instance_add(room_name="<room>", object_name="__mcp_bridge", x=0, y=0, layer="<instance_layer>", project_root=...)`

Option B: Spawn it from your own bootstrap/controller object in GML.

### Step 3: Run the game with bridge enabled

- `gm_run(project_root=..., background=true, enable_bridge=true)`
- `gm_bridge_status(project_root=...)` should report:
  - `server_running: true`
  - `game_connected: true`

When this is launched from an MCP client, bridge lifecycle logging stays off the JSON-RPC stdio transport. If the MCP session drops during `gm_run`, treat that as a transport bug rather than expected bridge output.

If `game_connected` is false, the bridge object likely is not instantiated.

### Step 4: Verify command path

- `gm_run_command("ping", project_root=...)` -> `pong`
- `gm_run_command("room_info", project_root=...)` -> `OK:<room> (<w>x<h>)`

### Step 5: Spawn an object and read its logs

1) Compute the room center:

- \(x = room_width / 2\)
- \(y = room_height / 2\)

2) Spawn:

- `gm_run_command("spawn o_test_spawn <x> <y>", project_root=...)`

3) Read logs:

- `gm_run_logs(lines=50, project_root=...)`

If the spawned object does not appear in logs, confirm its Create event calls `__mcp_log(...)`.

### Step 6: Stop the game

- `gm_run_stop(project_root=...)`

## Logging guidance (how to make logs visible to the bridge)

### Recommended pattern

Use `__mcp_log(...)` for any message you want visible to the MCP server:

```gml
// Example
__mcp_log("Hello from Create event");
```

### Common mistake

This only logs locally (IDE), not to the bridge:

```gml
show_debug_message("This will not appear in gm_run_logs");
```

If you want it in both places, call `__mcp_log(...)` (it also calls `show_debug_message` internally).

## Protocol (how the Python server and the game talk)

This is a simple newline-delimited, UTF-8 text protocol over TCP.
Messages are one-per-line, terminated by `\n`.

- Game -> Server:
  - `HELLO:{"protocol":2,"token":"<session token>"}\n` (required first line)
  - `LOG:<timestamp>|<message>\n`
  - `RSP:<cmd_id>|<result>\n`
- Server -> Game:
  - `CMD:<cmd_id>|<command>\n`

Notes:

- GameMaker `buffer_write(..., buffer_string, ...)` writes a NUL terminator (`\x00`).
  The server strips NUL bytes during receive so that parsing is stable across packets.
- The bridge supports one authenticated game connection per project. HELLO must arrive within three seconds.
- Each session owns an OS-assigned port and a fresh secret. Lines are limited to 1 MiB; buffered logs to 8 MiB.

## Uninstalling safely (avoid breaking the project)

Important: `gm_bridge_uninstall` removes the `__mcp_` assets and `.yyp` entries, but it does not remove room instances you may have placed.

If a room still contains an instance referencing `__mcp_bridge` after uninstall, the IDE may fail to load the project due to missing resource references.

Recommended uninstall flow:

1) Stop the game:
   - `gm_run_stop(project_root=...)`
2) Remove room instances of `__mcp_bridge`:
   - For each room:
     - `gm_room_instance_list(room_name="<room>", project_root=...)`
     - Find the instance whose `object_name` is `__mcp_bridge`
     - `gm_room_instance_remove(room_name="<room>", instance_id="<id>", project_root=...)`
3) Uninstall:
   - `gm_bridge_uninstall(project_root=...)`
4) Confirm:
   - `gm_bridge_status(project_root=...)` -> `installed: false`

## Troubleshooting

### [ERROR] "No .yyp file found ..."

Cause: `project_root` is not the directory containing the `.yyp`.

Fix:

- Run `gm_project_info(project_root=...)` and use its reported project directory as `project_root`.

### `server_running: false`

Cause: The bridge server has not been started.

Fix:

- Run `gm_run(project_root=..., background=true, enable_bridge=true)`

### `server_running: true` but `game_connected: false`

Most common causes:

1. **Another game is already running** for this project. Run `gm_run_stop()` first.
2. **Old bridge assets or missing credentials**. Reinstall the bridge and launch through gms-mcp.
3. **`__mcp_bridge` is not instantiated in the running game** (not placed in a room).
4. **The `instanceCreationOrder` array is empty** in the room's `.yy` file (see CRITICAL section below).
5. The game is running from a different build/project than the one you think.
6. Windows Firewall is blocking the connection (unlikely for localhost).

Fix:

- Run `gm_run_stop()` to ensure no other games are using the port.
- Reinstall older bridge assets, then launch through gms-mcp to provide the session credentials.
- Place an instance of `__mcp_bridge` in your startup room (see workflow Step 2), then restart via `gm_run`.
- **CRITICAL**: Verify the room's `instanceCreationOrder` includes the bridge instance (see below).

### CRITICAL: `instanceCreationOrder` must include the instance

**This is the most common cause of "game_connected: false" when the instance appears to be in the room.**

When you add an instance to a room (either via `gm_room_instance_add` or manually), the room's `.yy` file has TWO places that matter:

1. `layers[].instances[]` - The instance definition (position, object, etc.)
2. `instanceCreationOrder[]` - The order in which instances are created at runtime

**If `instanceCreationOrder` is empty or doesn't include your instance, the instance will NOT be created at runtime**, even though it appears in the room file.

Example of a BROKEN room file (instance exists but won't be created):
```json
{
  "instanceCreationOrder": [],  // EMPTY - instances won't be created!
  "layers": [
    {
      "instances": [
        {
          "name": "inst_abc123",
          "objectId": { "name": "__mcp_bridge", ... }
        }
      ]
    }
  ]
}
```

Example of a WORKING room file:
```json
{
  "instanceCreationOrder": [
    {
      "name": "inst_abc123",
      "path": "rooms/Room1/Room1.yy"
    }
  ],
  "layers": [
    {
      "instances": [
        {
          "name": "inst_abc123",
          "objectId": { "name": "__mcp_bridge", ... }
        }
      ]
    }
  ]
}
```

**How to fix**: Read the room's `.yy` file and ensure `instanceCreationOrder` contains an entry for each instance in `layers[].instances[]`. The entry format is:
```json
{
  "name": "<instance_name>",
  "path": "rooms/<RoomName>/<RoomName>.yy"
}
```

### Commands work but logs are missing

Most common cause:

- Your game code is using `show_debug_message` instead of `__mcp_log`.

Fix:

- Replace or supplement debug output with `__mcp_log(...)`, then restart the game.

### Logs/commands suddenly stop after changing code

Fix:

- If you changed Python: restart MCP.
- If you changed GML: restart the game via `gm_run`.

## Runtime bridge protocol 2 and live sessions

`gm_game_start` builds a throwaway snapshot of the project, starts it and waits for a bridge endpoint in the game to connect. It then serves `gm_game_command`, `gm_game_screenshot`, `gm_game_log`, `gm_game_status` and `gm_game_stop`. Each session listens on its own free port and owns a separate macOS bundle/save root, so different projects can run concurrently. A project lease protects its saves; a label lease protects its artifacts. Closing a game archives its evidence and releases both leases. Manual games survive server exit and remain discoverable through persisted process identity; a new server can inspect or stop them, but bridge commands belong to the launching server.

A game takes part by implementing this contract. Reinstall `__mcp_bridge` with `force=true` to upgrade older fixed-port assets (they carry no generated-asset line, so they count as edited). The installed bridge also works with `gm_run` / `gm_run_command`. It provides `ping`, `help`, `state`, `screenshot [name]` and `log_tail [count]` plus `goto_room`, `get_var`, `set_var`, `spawn`, `room_info` and `instance_count`; it has no `console`.

- **Transport**: TCP on `127.0.0.1`. The MCP server listens. The game connects out to the port in the `GMS_MCP_BRIDGE_PORT` environment variable. When the variable is not a valid port, or `GMS_MCP_BRIDGE_TOKEN` is empty, the game must not open a socket. Both values are supplied by gms-mcp at launch.
- **Framing**: UTF-8 lines ending in `\n`. NUL bytes are ignored.
- **Game to server**: `HELLO:<json>` as the first line within three seconds, with a required `token` field matching `GMS_MCP_BRIDGE_TOKEN` (other fields: `protocol`, `game`, `version`, `commands`); `RSP:<id>|<answer>`; optionally `LOG:<ms>|<text>`.
- **Server to game**: `CMD:<id>|<name> <arguments>`.
- **Answers**: one line. Plain text, JSON when it starts with `{` or `[` (returned parsed in `data`), or `ERR:<code> <message>` (returned as `ok: false` with `error_code`).
- **Checked on connect**: an endpoint whose HELLO does not declare `protocol` 2 or 3 (3 keeps the framing of 2 and adds command words) is reported as `RUNNING_UNSUPPORTED_ENDPOINT` and `gm_game_command` refuses it. When HELLO lists `commands`, any other command is refused before it is sent, with `error_code: "unsupported"` and `supported_commands`. Commands containing line breaks are rejected, never split.
- **Standard commands**: `ping` (answers `pong`), `help`, `state`, `screenshot [name]` (answers `{"file": "<absolute path>"}` after `screen_save`), `log_tail [count]` (answers `{"lines": [...]}`), `console <command line>` (answers `{"ok": true, "output": [...]}`). `input ...` is reserved for input injection.
- The installed endpoint is inert in builds not launched by gms-mcp. Uninstall it before release anyway; `gm_bridge_status` warns whenever bridge assets are installed.
