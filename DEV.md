# Dev info

## how work?
the engine runs at x location, and looks for the following types of modules to connect, aswell as their general flow:
- adapters ->  pre-process -> in-process -> and post-process -> adapters

## module overview

### the connection standard
> every module needs to do this

Every module is a process that connects to the engine over **WSS** (TLS; the
engine trusts only its self-signed cert, auto-pinned when `COCKATIEL_TLS_CERT`
points at `cockatiel_engine-rs/tls/cockatiel-cert.pem`, otherwise plain `ws://`).
On connect it sends a `ConnectionRequest` with a PIN (single-use, printed by the
engine on boot; `config.json` holds `engine_ip`/`engine_port`/`pin`); the engine
replies with a JWT `auth_token` + `module_instance_uuid7`. From then on every
`Container` carries `auth_token` + `module_name` + `module_instance_uuid7`.

Lifecycle requirements:
- Answer `AuthVerify` probes or the watchdog severs you (the one-file clients
  auto-answer; direct socket readers must answer manually).
- Re-register your `CommandsPayload` on every fresh connection — the engine
  forgets a session when the socket drops.
- Reconnect with backoff when the engine drops the socket (`reconnect_base_secs`
  doubling to `reconnect_max_secs`); a module that exits on disconnect leaves the
  watchdog to sever it.
- Your manifest (`cockatiel_module_info.json`) declares the pipeline stage
  (`capabilities`), launch/build commands, binary routes, per-module gates
  (`authority`/`min_rank`/`price`), and a `credentials` array describing the
  settings the TUI edits. `min_rank` is a 0-1 number (ranks are 0-1 floats;
  tier names are a display concern from the root `rank_chart.json`). The
  engine trusts the manifest `capabilities` over the requested
  `process_position` at registration time.

### adapters
the adapters are expected to be bi-directional, send and receive. 
> if you do not want your adapter to send messages, simply except the prompt and scilently drop it. cockatiel does not validate sent messages are send, only requests the module to do so.

Adapters declare `capabilities: "input"`, so they sit in the `inputs` stage, not
pre-process. They feed raw chat into the engine as `MessagePreProcess`, and can
send to a platform via `SendToPlatforms` (optionally targeting one
`channel_id`). They also push `ChannelStats` so modules can query live viewer
counts (`channel_viewers`).

### pre-process
pre-process modules are run **concurrently** on every message before the
sequential in-process chain. They can rewrite the message, hold it for audit, or
pass it through. They ack with `MessagePreProcess` (content preserved unless they
changed it). Command-owning pre-process modules (e.g. `clip`, `events`,
`fake-input`) only receive messages routed to their commands plus catch-alls.
Pre-process order is alphabetical; content-modified modules (banned-words,
score-messages) run as `inprocess` to guarantee ordering.

### in-process
in-process modules run **sequentially** in config order, each seeing the
`processed_message` produced by the previous one. They ack with
`MessageInProcess`, carrying `processed_message` (what the message became) and
`abandon_message` (drop it). The chain is ordered: `language-constrainer` first
(holds out-of-language messages for audit), then `banned-words` (censorship on
whatever the language gate let through), then the rest in config order.

Content-GENERATING modules run here too — e.g. `tts-rs` renders `!tts` speech
and attaches the audio to its `MessageInProcess` ack. The engine carries that
audio forward and hands it to the post-process displays **inline** on the
message (the same way a pre/in-process module's audio rides the pipeline). A
generator never talks to a consumer: there is no module-to-module query, so
`term-chat` simply plays whatever audio the finished message carries. Keeping
generators and consumers isolated is deliberate — it bounds the attack surface
and makes each module's input/output traceable in the pipeline record.

### post-process
post-process modules run **concurrently** after the chain, on the finished
message, and can return anything (they are display/archival consumers —
`term-chat`, `audit-viewer`). They ack with `MessagePostProcess`, and they
receive any audio the pre/in-process stages attached (played inline).


## One-file client imports

**Any program can be a module** — the only requirement is that it can connect to the engine over **WSS** (WebSocket over TLS). The engine accepts *only* `wss://` connections, so a client must speak TLS and trust the engine's self-signed certificate. The one-file clients below do this automatically: when `COCKATIEL_TLS_CERT` points at the engine's cert (`cockatiel_engine-rs/tls/cockatiel-cert.pem`, generated on first boot) they connect via `wss://` and pin that cert; with the variable unset they fall back to plain `ws://` (useful only against a non-TLS engine).

The one-file clients live in the [`cockatiel_lib`](https://github.com/vulbyte/cockatiel_lib) submodule; each implements the same contract (single-connection PIN→JWT auth, full 23-field `Container` codec, auto `AuthVerify` liveness answer, WSS + cert pinning):

| Language | One-line import | Client file |
|---|---|---|
| JavaScript | `import { connectToEngine } from 'cockatiel-lib-js';` | `javascript/lib-cockatiel.mjs` |
| Python | `from lib_cockatiel import CockatielClient` | `vulbyte/cockatiel_client-py` |
| Rust | `use cockatiel_client::CockatielClient;` | `vulbyte/cockatiel_client-rs` |
| C# | `using Cockatiel;` + `PackageReference` | `dotnet/Cockatiel.cs` |
| C | `#include <cockatiel_lib.h>` + 1 cmake link line | `c/cockatiel_lib.h` |
| C++ | `#include <cockatiel_lib.hpp>` | `cpp11/cockatiel_lib.hpp` |
| gdScript | `preload("res://cockatiel_lib.gd")` | `gdscript/cockatiel_lib.gd` |
| Odin | `import ck "cockatiel_lib"` | `odin/cockatiel_lib/cockatiel_lib.odin` |
| Java | `import cockatiel.Cockatiel;` | `java/Cockatiel.java` |
| Lua | `local lib = require("cockatiel_lib")` | `lua/cockatiel_lib.lua` |

See `cockatiel_lib/CLIENT_CONTRACT.md` for the exact wire behavior every client implements.

## Chat commands
The engine parses commands out of raw messages, sorts them, and routes them to
the module that owns them. A module subscribes by sending a `Commands` payload
(`commands_payload`) listing its commands; an **empty** list makes it a
catch-all (it receives everything). `alert_on_unknown_command` opts it into the
apology reply when a user tries an unregistered command under one of its flags.

**Global command token (engine-authoritative):** engine config `command_token`
defaults to `"!"`. Any non-empty string with no whitespace or control
characters is accepted (ASCII expected; UTF-8 is unofficial), and invalid values
fall back to `"!"`. Module/adapter registration `command_flag` values are
normalized/ignored for routing (registration sends an empty flag and the engine
normalizes it to the global token); per-module `command_flag` config and README
documentation have been pruned and the key is deprecated — modules no longer
read, backfill or write it, and old configs containing it are tolerated and
ignored. The engine parses `<token><command>`, routes to
subscribed/alerting/catch-all modules, and handles `<token>help` and
`<token><target> restart`. The token hot-reloads: a watcher polls
`command_token` config about once a second, hot-updates the registry, logs
`[engine] command token changed to ...`, and actively pushes a
`DatabaseQueryResult` with reserved `query_id = "engine_command_token"` and
JSON blob `{"command_token":"<token>"}` to every connected authenticated
module/adapter. It is also exposed as `command_token` in `engine_info` and
injected as `COCKATIEL_COMMAND_TOKEN` into launched module env (terminal launches
too; background builds use the snapshot taken at build start). Persisted
`command_aliases.json` records aliases under the current token; unknown/supervised
listings render the current token.

Syntax: `<token><command> <flag:value(optional)> <args>` — e.g. (with the default
token) `!demerit @user saying offensive things` or
`!tts -p 2 -r 1.4 -v 88 hey!`. Flag names ship without the `-` (the engine
strips it); both `-p 2` and `-p:2` are accepted, bare `-d` is a boolean. Flag
values are validated against the owner's registered `Flag` definitions
(`ANY`/`OPTIONS`/`RANGE`).

`Command.raw_args` (additive proto field 5) carries the exact trimmed text after
`<token><command>`; the engine populates it from `parse_command`, and standalone
commands preserve supplied `raw_args`. All command modules and the four adapters
read `cmd.raw_args` for arguments and no longer scan `raw_message` for the
command prefix (`raw_message` remains for display/non-command content and
moderation); modules use the engine `cmd.command_flag` for help/usage/display.
The additive field is synced to the JS/Python proto copies in `cockatiel_lib`.

Flow: does the message start with the engine command token? → is the command
known? → route it **only** to the owning module + catch-alls (skips the rest of
the preprocess fanout). The parsed `Command` (with flag values and `raw_args`)
rides on `ChatMessage.command` for downstream modules. `<token>help` lists every
registered command. What a module returns depends on its position: pre-process
can return anything, in-process expects a message, post-process can return
anything.

Note: the engine's `<token>help` and invalid-command replies target the **source
channel** (the message's `channel_id` flows to `SendToPlatforms`; multi-channel
adapters route it, single-channel adapters are unaffected).

**Built-in restart:** admins/owners (`UserData.is_admin || is_owner`, checked
only after successful user-DB enrichment so the decision uses trusted
`user_data`) can restart any engine-supervised module from chat with
`<command_token><existing command> restart` (e.g. `!roll restart`, `!fish
restart`) or `<command_token><manifest name> restart` for modules without a chat
command (e.g. `!twitch-adapter restart`, `!web-chat restart`). The engine's
global `command_token` is authoritative (registration `command_flag` values are
normalized and ignored for routing); `<token>help` takes precedence and extra
args are not treated as restart. The case-insensitive target resolves in order:
discovered manifest/module name → live `CommandRegistry` owner → persisted
`command_aliases.json` per-`(flag, command_name)` alias fallback (next to
`config.json`/`modules.json`, recorded whenever modules register commands under
the current token; legacy `{module:[names]}` files migrate as `!` aliases;
unique matches only). The alias fallback lets crashed modules with different
command words (`!bannedwords`, `!screen`, `!pred`) still be restarted.
Unknown targets reply using the current token and list all supervised modules
with their aliases (alias list truncated if long; adapters/displays/crashed
modules included; core components like tui/user-db/test-runner/launcher are not
supervised); non-admin/owner attempts get a denial reply.

**In-use confirmation:** if the resolved module is currently connected/running/
building/restarting, the restart is not immediate — chat warns the module is in
use and asks the same admin/owner to reply `y`/`yes` or `n`/`no` on the same
platform/channel within the confirmation timeout (`restart_confirm_timeout_secs`,
default 60s). Pending confirmations live in engine state keyed
by expiry and user/channel/platform; `y`/`n` replies trigger trusted user-DB
enrichment and are consumed engine-side (never routed to modules). `yes`
proceeds with the restart, `no` cancels; expired, wrong-user, untracked or
non-admin replies fail closed. Not-in-use modules restart immediately without a
prompt.

On acceptance the engine flushes its immediate reply to the adapter socket via
an engine outbound flush barrier (a sentinel intercepted by the connection
writer), waits a 200 ms post-flush grace, then gracefully stops the target: a
live session gets protocol `Shutdown` and up to ~2s to disconnect; tracked
children/builds are stopped/cancelled; an untracked module still connected after
shutdown aborts the relaunch (no duplicate spawn) and reports failure. Twitch,
Kick, Discord and YouTube adapters drain their internal outbound platform-send
queues FIFO (drain marker + bounded timeout/ack) on protocol `Shutdown` before
exiting, so restart replies are not dropped. If a previously connected module
never reconnects chat gets a follow-up failure; when the new instance connects
chat gets `` `module` restarted. `` (timeouts from the engine config: direct
connect 60s, build 600s, early failure after 2s for non-terminal modules; see
the restart-timeout table above). A manual-restart hold
keeps profile reconcile from racing stop/start during restart/rebuild (refreshed
during long builds, expiry-based fallback).

**Manual restart override:** an admin restart command for a module that is
disabled in the active profile (or `live_only` while offline) assumes the admin
wants it launched. After a successful start/relaunch the module is marked
manually running in `ProcessTable`; profile reconcile treats it as wanted (won't
stop it) until the engine restarts, the module is explicitly stopped/deleted
(lifecycle `module_stop`/`module_delete` clears the override), or the active
profile changes. Overrides are profile-scoped: until a profile switch, a
restarted out-of-profile module keeps running; switching to a profile that
omits it clears the override and stops it, while a profile that includes it
keeps it running normally. Auto active-name transitions (`not_live` <->
`currently_live`) also count as a profile switch. The override is in-memory
only — an engine restart resets it — and survives restart-hold expiry and
internal stop/relaunch during `start`.

Rebuild behavior: a fresh prebuilt binary runs directly; a stale/missing/forced
binary runs `build_command`/`build_flags` in the module dir (default `cargo
build --release` for Cargo modules; e.g. term-chat `bash build.sh`) in a
background Tokio task. `start_module` returns `building=true` immediately;
failure logs the build output tail and rolls back a stale prebuilt binary (a
missing one is not launched). A fresh per-launch JWT is minted at final spawn;
stop/delete/shutdown cancel in-flight builds; duplicate aliases sharing a source
dir dedupe builds. Manual restarts are staleness-aware by default (`force=false`):
chat restart and `module_restart` rebuild only when the source is outdated, and
relaunch if up to date. Explicit `"force": true` in `module_start`/`module_restart`
payloads still forces a rebuild; `"force": false` is explicit false/default.
`module_list` and profile reconcile see explicit building state.

Staleness inputs include Cargo files (`Cargo.toml`, `Cargo.lock`, `build.rs`,
`root_file`, recursive `src`/build scripts), `include_str!`/`include_bytes!`/
`include_dir!` targets (relative to the source file, safe lexical normalization,
excluding runtime/manifest names such as `config.json`,
`cockatiel_module_info.json`, `*.test.json`), root `*.proto`, build.rs
`cargo:rerun-if-changed=` targets, and recursive local Cargo `path = "..."`
dependencies (including shared `cockatiel_lib/rust/cockatiel-client`/
`cockatiel-proto` and proto's build.rs rerun target; bounded traversal handling
cycles/symlinks/ignored dirs). Runtime config/data (config.json, `*.db`, logs,
`.env`, images/clips/cache), `target/`, `.git`, `node_modules`, and hidden files
stay ignored. Git-rev dependencies remain untracked by mtime (use force rebuild).

### Engine config: command token and restart timeouts

`cockatiel_engine-rs/config.json` holds `command_token` (default `"!"`) and the
restart-flow timeouts below. These tune restart timing, are backfilled with
defaults when missing on load, and persisted.

| Key | Default | Purpose |
|---|---:|---|
| `command_token` | `"!"` | Global command prefix (`<token><command>`) |
| `restart_grace_ms` | `200` | Grace after flushing the reply before stopping |
| `restart_shutdown_timeout_secs` | `2` | Wait for graceful protocol `Shutdown` disconnect |
| `restart_child_settle_secs` | `1` | Settle wait after stopping children |
| `restart_early_fail_settle_secs` | `2` | Early-failure detection wait for non-terminal modules |
| `restart_direct_timeout_secs` | `60` | Wait for a direct relaunch to reconnect |
| `restart_build_timeout_secs` | `600` | Wait for a rebuild/relaunch to reconnect |
| `restart_confirm_timeout_secs` | `60` | In-use confirmation `y`/`n` expiry |
| `restart_hold_secs` | `120` | Manual-restart hold against profile reconcile |

## Module manifest reference
Each module in `modules/` (or anywhere the TUI searches) declares a `cockatiel_module_info.json` telling Cockatiel how to launch it, what it does, and where it plugs into the pipeline. It is parsed with **strict JSON** (`serde_json`) — no comments. Modules that connect remotely, or are managed by another application (e.g. in-game communication), don't need a manifest.

Fields:

- `name` — **required**, no spaces, lowercased for standardization. How the engine knows and displays the module.
- `description` — human-readable summary; shown in the TUI and at the top of the credential form.
- `version` — free-form string, no formatting enforced.
- `capabilities` — where the module sits in the pipeline, one of:
  - `input` — provides chats that need processing (the platform adapters).
  - `preprocess` — runs before in-flight handling, mainly archival and moderation (e.g. banned-words, language-constrainer).
  - `inprocess` — modifies the chat in flight: censoring, swapping words, telling the engine to drop a message via a flag, etc.
  - `postprocess` — runs after the message is processed: chatbots, TTS, chat displays.
  - `output` — a display/consumer module; treated as `postprocess` in the pipeline ordering.
- `root_file` — the file the launcher needs to run.
- `launch_command` — the command to run it (`cargo run`, `python3`, `node`, …). Empty string for a prebuilt compiled binary.
- `command_flags` — extra flags appended to the launch command. (Not to be
  confused with the removed/deprecated per-module `command_flag` config:
  module/adapter `command_flag` values are legacy/ignored for routing — the
  engine's global `command_token` is authoritative, and modules use the engine
  `cmd.command_flag` for help/usage/display.)
- `autostart` — whether Cockatiel should consider the module safe to launch automatically once configured. (Note: the TUI currently starts all modules disabled; this flag is honored for registry/ordering and crash-loop handling.)
- `terminal` — launch the module in its own terminal window (term-chat, audit-viewer).
- `credentials` — declared secrets/settings the operator fills in via the TUI credential prompts. Each entry has `key`, `label`, `sensitive` (masked on screen), `list`, `optional`, and `env` (the environment-variable name it maps to). Sensitive fields are stored in the module's `.env`; non-sensitive fields go in `config.json`.
- `binary` — prebuilt binary routes per OS → CPU architecture (e.g. `macos`/`aarch64`). When present and the file exists, the supervisor runs it directly instead of compiling. A legacy `os → path` form is also accepted.
- `build_command` / `build_flags` — how to build the module when no (fresh) binary exists. Falls back to `cargo build --release`.
- `unresponsive_timeout_secs` / `probe_response_secs` — optional per-module overrides for the engine's dead-air liveness probing.

**Config convention:** module settings live in `config.json`'s `module_specific`
(non-secret) or the module's `.env` (secrets, owner-only), and a module should
**create the value with its default when it's missing** — so every setting always
exists and is editable in place.

Example (strict JSON):

```json
{
  "name": "example-module",
  "description": "An example Cockatiel module.",
  "version": "0.1.0",
  "capabilities": "postprocess",
  "root_file": "./main.rs",
  "launch_command": "cargo run",
  "command_flags": ["--release"],
  "autostart": true,
  "terminal": false,
  "credentials": [
    {
      "key": "api_key",
      "label": "API Key",
      "sensitive": true,
      "list": false,
      "optional": false,
      "env": "EXAMPLE_API_KEY"
    }
  ],
  "binary": {
    "macos": {
      "aarch64": "target/release/example_module",
      "x86_64": "target/release/example_module",
      "arm": "target/release/example_module"
    },
    "linux": {
      "aarch64": "target/release/example_module",
      "x86_64": "target/release/example_module",
      "arm": "target/release/example_module"
    },
    "windows": {
      "aarch64": "target/release/example_module.exe",
      "x86_64": "target/release/example_module.exe",
      "arm": "target/release/example_module.exe"
    }
  },
  "build_command": "cargo",
  "build_flags": ["build", "--release"]
}
```

## Architecture

**Repos.** Every component is its own repository and builds **standalone** or runs together over the WS/protobuf protocol: the protocol lives in `vulbyte/cockatiel_proto` (a Rust crate), the client SDKs in `vulbyte/cockatiel_client-rs` / `-py`, and each module in its own `vulbyte/cockatiel_module-*` repo. Consumers pin the client/proto by **exact commit SHA** (`rev =`), so the wire format a module is built against never shifts underneath it. The engine, TUI, user-database, and test-runner live in their own repos too; this monorepo tracks everything as submodules.

**Pipeline.** An adapter sends a message into the engine, which inserts it into the timeline database as `queued`, then runs the 5-state chain: `queued` → pre-process fanout (concurrent) → in-process chain (sequential) → post-process fanout (concurrent) → marked `complete`. Every stage is acked; the timeline table *is* the queue, so a restart just re-queues anything still in flight. Messages flagged for audit are held (`audit` status) until a moderator approves (→ `complete`) or rejects (→ `failed`, row kept). Errors land in the timeline with `failed` status for later review. Displays (term-chat, audit-viewer) connect as post-process/output consumers and render the finished messages.

**User database.** `cockatiel_user_database-rs` (now a submodule of the engine at `cockatiel_engine-rs/modules/cockatiel_user_database-rs`) is a separate WebSocket service holding users, scores, roles, and per-user key/values. The engine is its only privileged client; mod commands (`merit`, `demerit`, `ban`, `timeout`) map onto it. Platform roles (owner/mod/sponsor) are verified on login and merged with the user-db tier. User ranks are 0-1 floats computed server-side by the user-db (see `compute_rank`); the tier NAME displayed for a rank comes from the repo-root `rank_chart.json`, shared by the engine, the TUI and term-chat.

**TUI as supervisor.** `modules/cockatiel_module-tui_v2-rs` (the v2 TUI — a Blender-inspired
BSP layout engine) is the operator's control surface. It launches the engine +
user database, discovers and registers modules, starts/stops/rebuilds them
(prebuilt binary → rebuild → crash-recovery ladder), edits their
`.env`/`config.json` in place, answers approval/credential prompts, and streams
live logs. The v1 TUI is retired and archived under `legacy/cockatiel_tui-rs/`.

**Remote node.** `cockatiel_engine-rs/node` (`cockatiel-node`) is a headless
placement daemon: it connects to an engine over pinned TLS with a shared token,
reports its module inventory, and starts/stops module processes on the engine's
command. Launch it with `./RUN-UNIX.sh --remote`; see
[`cockatiel_engine-rs/node/README.md`](cockatiel_engine-rs/node/README.md) for
config, data files, protocol, and current limitations.

**Security model.**

- **PIN + JWT name-trust.** A first connection proves the PIN; thereafter every message carries a JWT whose `name` claim must match the container's `module_name` — a valid token can't be replayed under a trusted name (like the TUI) to reach gated capabilities. The PIN remains the master key for first connections. Blank/`unnamed_module` identities are rejected outright, and the supervisor forces each module's identity via `--name`.
- **WSS-only transport + cert pinning.** The engine generates a self-signed certificate on first boot (`tls/cockatiel-cert.pem`) and accepts **only** `wss://` — a plain `ws://` connection fails the TLS handshake and is dropped before any frame. Clients pin that exact cert (via `COCKATIEL_TLS_CERT`, which the supervisor sets on every module it launches); it is never trusted implicitly, so a man-in-the-middle with a different cert is rejected.
- **Module approval via prompts.** Connecting modules are not silently trusted: the engine raises a `Prompt`, the TUI (or term-chat) shows an approve/deny dialog, and the decision persists. Modules can also raise prompts (e.g. "enter the YouTube video ID"), answered in the TUI's prompts window.
- **Secrets vs settings.** Secrets (engine PIN/JWT secret, module tokens, OAuth keys) live in owner-only `.env` files; non-secret settings live in `config.json`. Sensitive credential fields are masked on screen. The PIN is delivered to modules via `COCKATIEL_PIN` env — never on the command line.
- **Credential isolation.** `module_list` redacts other modules' secrets (only the TUI and term-chat's OAuth-login may read them); `set_credentials` and `engine_info` (PIN) are control-surface-only — one module can't read or rewrite another's credentials.
- **Read-only data boundary.** Modules can only run `SELECT`/`WITH`/`EXPLAIN` queries against the timeline; writes go through gated engine queries. The timeline and user-db write periodic snapshots to backup paths, and the TUI warns loudly if no backup is configured.
