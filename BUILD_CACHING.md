# Build Caching & Release Profile

**Status:** Implemented (2026-11-06)
**Depends on:** nothing — independent of the supervision rewrite.

## Goal

Two things:

1. Set the default release optimization to `opt-level = 3` with **fat LTO**
   (`lto = true`) across every crate.
2. Stop rebuilding binaries that are already up to date when a user builds
   locally — once built, nothing recompiles until an update touches the source.

Fat LTO makes builds slow, which is exactly why the caching gate matters.

## Current state

- No `[profile.release]` (or `[profile]`) exists anywhere in the repo — all 39
  crates build with Cargo defaults (`opt-level = 3`, no LTO).
- Builds are plain `cargo build --release` in `RUN-UNIX.sh:135-137`,
  `RUN-WINDOWS.bat`, and the package scripts; there is no "skip if the binary
  already exists" logic (only Cargo's own incremental compilation, plus
  `Swatinem/rust-cache` on two CI jobs).

## Release profile

Add a single root `.cargo/config.toml`:

```toml
[profile.release]
opt-level = 3
lto = true        # fat
```

Cargo config discovery walks up from the working directory; every build entry
point (`RUN-*.sh`, `scripts/package-*.sh`, the launcher's `build_from_source`,
and per-module `build.sh`/`run.sh`) runs from the repo root or a subdirectory,
so the file resolves for all crates. Fallback if a crate is ever built from
outside the tree: a per-crate `[profile.release]` in that crate's `Cargo.toml`.

## Skip-if-up-to-date caching

Add a `needs_build` gate before each `cargo build --release`: skip when
`target/release/<bin>` exists **and** is newer than the crate's inputs
(`Cargo.toml`, `Cargo.lock`, `build.rs`, and the newest `src/**/*.rs`).

Apply to:

- `RUN-UNIX.sh` (engine, user-db, TUI)
- `RUN-WINDOWS.bat` (same three)
- `scripts/package-release.sh` and `scripts/package-modules.sh` (their per-crate
  build loops) — for local runs; CI release jobs should keep forcing a clean
  build.

`.gitignore` already ignores `target/`, so cached binaries are local-only and
never committed.

## Staleness inputs & limitations

The engine's staleness check now covers more than the crate's own Cargo files:
`include_str!`/`include_bytes!`/`include_dir!` targets (relative to the source
file, safe lexical normalization, excluding runtime/manifest names such as
`config.json`, `cockatiel_module_info.json`, `*.test.json`), root `*.proto`,
build.rs `cargo:rerun-if-changed=` targets, and recursive local Cargo
`path = "..."` dependencies (including shared `cockatiel_lib/rust/cockatiel-client`/
`cockatiel-proto` and proto's build.rs rerun target; bounded traversal with
cycles/symlinks/ignored dirs handled). Runtime config/data, `target/`, `.git`,
`node_modules` and hidden files stay ignored.

Remaining limitations:

- Checks rely on mtime, so clock skew or coarse filesystem timestamps can miss
  or spuriously trigger a rebuild.
- Git-rev dependencies (`rev = ...`) are not tracked by mtime; manual restarts
  (chat restart and `module_restart`) default to staleness-aware (`force=false`,
  rebuild only if source is outdated) and accept explicit `"force": true`;
  `module_start` also accepts `force: true` to force a rebuild.
- CI release jobs still always clean-build; the gate is for local users.

## Open questions

- Should the CI release jobs skip the gate entirely (always clean-build) or also
   use it? (Remerit: CI always clean-builds; the gate is for local users.)
