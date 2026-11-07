# Engine-Owned Supervision & Single-WS Control Surface

**Status:** In progress — increment 1 foundation landed (2026-11-06)
**Drives:** live-only automation, headless engine, remote TUI, future web UI

## TL;DR

Today the **TUI** is the process supervisor: it walks the module tree on disk,
writes manifests and `.env` files, spawns/kills module child processes, runs the
autostart + crash-retry ladder, and even launches the engine itself. The engine
only *observes* module reachability over WebSocket. That model cannot run
headless, cannot let the TUI run on another machine, and cannot be mirrored by a
web UI — a browser can neither spawn processes nor touch the filesystem.

The rewrite moves **all** process supervision and module-tree filesystem work
into the engine. The TUI — and a future web UI — become pure clients speaking
the existing protobuf-over-WebSocket protocol on a **single** connection.

## Constraints (locked)

1. **One WebSocket connection.** A browser has only WS (no raw TCP, no `spawn`).
   The control surface must be 100% WS. (The engine's WS server is already
   `tokio-tungstenite` and already accepts arbitrary clients.)
2. **Headless.** The engine must start/stop/restart/autostart modules with no
   TUI present (systemd/launchd or the launcher module bootstraps it).
3. **Remote + web.** TUI and web UI are interchangeable; the web UI mirrors TUI
   features. `cockatiel_lib/javascript/` already provides the proto bindings for
   a browser client.
4. **Live-only** (the original feature) is an engine-side automation on top of
   this, not a TUI feature.
5. **Per-module `.env` ownership.** Each module owns its own `.env` file on the
   engine's host; the engine writes/manages that file and the module reads it
   (via `env::var`) when it launches. Credentials never leave the engine's host
   and never cross the WS to a remote control surface.

## Current architecture (what actually runs where)

| Responsibility | Today | File refs |
|---|---|---|
| Module discovery (walk tree, parse manifest) | TUI (`discover_plugins`) + engine (`ModuleRegistry`) — **both** | TUI `plugins.rs`; engine `module_manager.rs:231` |
| Autostart launch | TUI (`auto_start_once`) | `main.rs:3089` |
| Process spawn/kill (module + engine) | TUI (`resolve_launch`, `ProcessTable`, `launch_engine`) | `supervisor.rs:976,1922` |
| Crash retry ladder / `module_runs` | TUI (`AppState.module_runs`) | `app.rs:679` |
| Manifest edit (autostart/price/rank/authority) | TUI writes JSON directly | `main.rs:4196-4230` |
| Credential `.env` writing | TUI (`EditCredentials`) | `main.rs` |
| Connection config (ip/port/pin/position) | Engine (`auto_config`) | `auto_config.rs:86` |
| Module reachability/status | Engine (observes WS connects) | `queries.rs module_list` |
| Control-surface authz | Engine (`caller_gate`, `surface:control`) | `queries.rs:660-690, 4358-4383` |

The smoking gun: engine `main.rs:2158` — *"The TUI still owns launching
processes."*

## Target architecture

```
              ┌─────────────── single WebSocket (protobuf) ───────────────┐
              │                                                          │
   ┌──────────┴─────────┐   ┌───────────────────────────┐   ┌────────────┴────────┐
   │  TUI (any machine) │   │         ENGINE            │   │  Web UI (browser)  │
   │  pure control      │   │  + module-tree FS owner   │   │  pure control      │
   │  surface           │   │  + process supervisor     │   │  surface           │
   └────────────────────┘   │  + autostart/live-only    │   └─────────────────────┘
                            │  + crash retry            │
                            └─────────────┬─────────────┘
                                          │ spawn/kill
                            ┌─────────────▼─────────────┐
                            │   module child processes  │
                            │   (each reads its .env)   │
                            └───────────────────────────┘
```

The engine becomes the single owner of the module tree **on the machine it runs
on**. Clients send *intents* (`start_module {name}`, `stop_module {name}`,
`set_autostart {name, value}`); the engine does the FS/process work and streams
status back.

## What moves into the engine

1. **Process supervisor** — a `ProcessTable` equivalent (PID map, start/stop/
   restart, crash-retry ladder). Precedent for engine-side spawning exists: the
   test-runner path (`queries.rs:2401`).
2. **Launch resolution** — `resolve_launch`/`module_run_parts` logic (manifest
   `launch_command`/`root_file`/`command_flags`/`binary` routes → command+args).
   Manifest fields already live engine-side (`module_manager.rs`), so this is
   mostly porting `supervisor.rs` logic.
3. **Autostart** — `auto_start_once` moves from TUI to engine (fires on engine
   boot).
4. **Live-only automation** — engine checks the aggregate "any stream live"
   (from `SharedChannelStats`, `main.rs:92`) at a **configurable interval** (new
   config key, e.g. `stream_live_check_secs`) and starts/stops `live_only`
   modules on transitions.
5. **Manifest editing** — `set_autostart`/price/rank/authority become engine
   queries writing the manifest file (engine owns FS). The TUI's config-editor
   manifest rewrite moves behind these ops.
6. **Credentials / `.env`** — the engine writes each module's `.env` on its own
   host (from an operator-supplied credential set, or from the adapter's
   auto-acquired values); the module reads it via `env::var` on launch. The
   remote control surface only submits credential *values* over WS when the
   operator fills them in; it never reads them back.

## Protocol changes

New virtual queries (same `DatabaseQuery` envelope, `classify_query`/
`caller_gate` route) gated to `surface:control` / `surface:control-child`:

- `module_start {name}` / `module_stop {name}` / `module_restart {name}` /
  `module_rebuild {name}`
- `module_set_autostart {name, value}` / `module_set_live_only {name, value}`
- `module_set_manifest {name, patch}` (price/rank/authority/etc.)
- `module_credentials_set {name, fields}` / `module_credentials_clear`
- `stream_live` (read: `{live, platforms}`) — for live-only status display
- status already streams via `module_list` (`connected_at`/`shutdown_at`/
  `alive`/`ram_bytes`), which a remote client reads purely over WS.

`SetPollSet` (already in `WsCommand`) covers the web UI's polling model
unchanged.

## AuthN/AuthZ

The control-surface gate already exists (`surface:control`,
`surface:control-child` permissions; `cockatiel-tui-child` recognized at
`queries.rs:4375`). New write ops inherit the same `control_surface` gate. The
web UI is a new control-surface identity needing its own permission (e.g.
`surface:web`) or reusing `surface:control`, decided with the auth-token
handshake (`auth.rs`).

## Sequencing (increments)

1. **Engine process supervisor** — port spawn/kill/restart/retry;
   `start/stop/restart` queries; TUI switches to those (remote works).
   - **Done (foundation):** `cockatiel_engine-rs/src/supervision.rs` — a
     `ProcessTable` (spawn/kill/restart, own process group, `COCKATIEL_PIN` via
     env) and `build_launch_command` (manifest `launch_command` + `command_flags`
     + `--ip/--port/--pin/--name` connection args, macOS Rosetta `arch` prefix).
   - **Done (wiring):** `module_start`/`module_stop`/`module_restart` virtual
     queries, gated to `surface:control`, dispatching to `module_lifecycle` in
     `queries.rs` against a shared `ProcessTable`. Uses the manifest
     `launch_command`/`command_flags` path (no binary-route/rebuild yet).
   - **Done (launch env):** the engine injects `COCKATIEL_TLS_CERT`,
     `COCKATIEL_DATA_DIR`, and `COCKATIEL_MODULE_DATA_DIR` when spawning, so a
     module can reach the engine over WSS and resolve its own data dir (rank
     chart + module paths are inherited from the engine's environment).
   - **Done (TUI switchover):** the TUI's `request_launch` and `StopModule`
     now send `module_start`/`module_stop` to the engine instead of spawning/
     killing module children locally; `ws_command_tx` is threaded through the
     launch call sites. The TUI is now a pure remote control surface for
     modules (it still bootstraps the engine + user-db locally). The local
     crash-ladder/monitor is dormant for modules — engine-side crash-restart is
     a later increment.
   - **Done (launch resolution):** `resolve_launch` runs a prebuilt binary from
     the module data dir when the manifest's `binary` route resolves, else
     falls back to `launch_command` (`cargo run`). Rebuild-on-demand and
     stale-process reaping remain follow-ups.
   - **Done (autostart + live-only):** the engine autostarts `autostart`
     modules at boot, and a supervision task reconciles `live_only` modules
     against aggregate stream liveness (`stream_live`, `any_stream_live`) on
     `stream_live_check_secs` (default 30). The TUI shows a `LIVE` column
     (`Shift+L` toggles, writing the manifest's `live_only` flag).
   - **Next:** rebuild-on-demand, stale-process reaping, engine-side
     crash-restart, and the headless bootstrap + web UI.
2. **Autostart migration** — engine boots autostart modules; TUI drops
   `auto_start_once`.
3. **Live-only** — `live_only` manifest field, `stream_live` aggregate,
   configurable interval, start/stop on transitions.
4. **Manifest + `.env` FS ownership** — engine writes manifests and each
   module's `.env`; TUI (then web UI) edit via queries.
5. **Headless bootstrap + web UI** — launcher/systemd boots engine; web UI on
   `cockatiel_lib/javascript`.

## Open questions (to resolve during build)

- Terminal-emulator selection (`terminal` manifests, `supervisor.rs` terminal
  toggles) — engine-side spawning a GUI terminal for `terminal: true` modules on
  a headless box? Likely headless-only modules must be `terminal: false`.
- `launch_engine` self-supervision: who restarts the engine on crash when
  headless (systemd/launchd vs. launcher module)?
- Web-UI control-surface auth: separate permission or shared with TUI?
