#!/usr/bin/env bash
#
# setup-rig.sh — idempotent setup for the Cockatiel placement node on the
# stream rig (NixOS). Replaces the long manual build/run command list.
#
# Recommended invocation (works without copying the script to the rig):
#   ssh vulbyte@100.72.222.108 bash -s -- 9741 < scripts/setup-rig.sh
#
# Args/env:
#   [port]                        listen port (default 9741 / COCKATIEL_RIG_PORT)
#   --repo <path>                 repo checkout (default ~/cockatiel / COCKATIEL_RIG_REPO)
#   --data-dir <path>             node data dir (default ~/.cockatiel-node / COCKATIEL_RIG_DATA_DIR)
#   --name <name>                 node display name (default stream-rig / COCKATIEL_RIG_NODE_NAME)
#   --reset                       clear a stale pinned_engine_fingerprint before start
#
# What it does:
#   1. verifies the repo; best-effort `git pull --ff-only` and
#      `git submodule update --init --recursive` (skips/fails soft rather than
#      overwriting local changes).
#   2. finds the NixOS gcc/cc wrapper + Rust cargo, builds release
#      `cockatiel-node` and TTS (`cockatiel_tts_rs`) only when sources changed.
#   3. finds a runtime lib dir containing libstdc++.so.6 for the node
#      (needed by the prebuilt TTS module child).
#   4. writes ~/.config/cockatiel-node.env (0600) with only listen-mode vars.
#   5. installs ~/.config/systemd/user/cockatiel-node.service, enables linger,
#      reloads/enables/restarts it, and verifies the listener on <port>.
#
# Stop with: systemctl --user stop cockatiel-node.service
# Logs:      journalctl --user -u cockatiel-node -f

set -euo pipefail

PORT="${COCKATIEL_RIG_PORT:-9741}"
REPO="${COCKATIEL_RIG_REPO:-$HOME/cockatiel}"
DATA_DIR="${COCKATIEL_RIG_DATA_DIR:-$HOME/.cockatiel-node}"
NODE_NAME="${COCKATIEL_RIG_NODE_NAME:-stream-rig}"
RESET=0

die() { printf 'setup-rig: %s\n' "$*" >&2; exit 1; }
warn() { printf 'setup-rig: WARN: %s\n' "$*" >&2; }
info() { printf '==> %s\n' "$*"; }

expand_home() {
  case "$1" in
    "~") printf '%s\n' "$HOME" ;;
    "~/"*) printf '%s/%s\n' "$HOME" "${1#\~/}" ;;
    *) printf '%s\n' "$1" ;;
  esac
}

usage() {
  sed -n '2,30p' "${BASH_SOURCE[0]}" 2>/dev/null | sed 's/^# \{0,1\}//' || true
}

while [ $# -gt 0 ]; do
  case "$1" in
    --reset) RESET=1 ;;
    --repo)
      [ $# -ge 2 ] || die "--repo requires a path"
      REPO="$2"; shift ;;
    --repo=*) REPO="${1#*=}" ;;
    --data-dir)
      [ $# -ge 2 ] || die "--data-dir requires a path"
      DATA_DIR="$2"; shift ;;
    --data-dir=*) DATA_DIR="${1#*=}" ;;
    --name)
      [ $# -ge 2 ] || die "--name requires a value"
      NODE_NAME="$2"; shift ;;
    --name=*) NODE_NAME="${1#*=}" ;;
    --port)
      [ $# -ge 2 ] || die "--port requires a port"
      PORT="$2"; shift ;;
    --port=*) PORT="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option '$1' (try --help)" ;;
    *)
      if [[ "$1" =~ ^[0-9]+$ ]]; then
        PORT="$1"
      else
        die "unexpected argument '$1' (expected a port number)"
      fi
      ;;
  esac
  shift
done

[[ "$PORT" =~ ^[0-9]+$ ]] || die "port must be numeric: $PORT"
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "port out of range: $PORT"
[ -n "$NODE_NAME" ] || die "node name must not be empty"

REPO="$(expand_home "$REPO")"
DATA_DIR="$(expand_home "$DATA_DIR")"
REPO="${REPO%/}"
DATA_DIR="${DATA_DIR%/}"

TMP_FILES=()
cleanup() {
  local f
  for f in "${TMP_FILES[@]:-}"; do
    [ -n "$f" ] && rm -f "$f" 2>/dev/null || true
  done
}
trap cleanup EXIT

run_timeout() {
  local secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
  else
    "$@"
  fi
}

# ── 1. Repo + best-effort sync ────────────────────────────────────────────
info "Checking repository at $REPO"
[ -d "$REPO/.git" ] || die "not a git repo: $REPO (clone cockatiel there or pass --repo)"
[ -f "$REPO/cockatiel_engine-rs/Cargo.toml" ] || die "cockatiel_engine-rs submodule missing under $REPO (submodule init failed?)"
[ -d "$REPO/modules" ] || die "modules directory missing under $REPO"
command -v git >/dev/null 2>&1 || die "git not found on PATH"

info "git pull --ff-only (best effort)"
if ! GIT_TERMINAL_PROMPT=0 run_timeout 90 git -C "$REPO" pull --ff-only; then
  warn "git pull --ff-only failed (offline, local changes, or non-fast-forward); continuing with current checkout"
fi

info "git submodule update --init --recursive (best effort, no forced overwrite)"
if ! GIT_TERMINAL_PROMPT=0 run_timeout 240 git -C "$REPO" submodule update --init --recursive; then
  warn "submodule update failed or found local changes; continuing with existing submodules"
fi

# ── 2. Toolchain: Rust + NixOS gcc/cc wrapper ─────────────────────────────
if [ -x "$HOME/.cargo/bin/cargo" ]; then
  case ":$PATH:" in
    *":$HOME/.cargo/bin:"*) ;;
    *) export PATH="$HOME/.cargo/bin:$PATH" ;;
  esac
fi
if [ -f "$HOME/.cargo/env" ] && ! command -v cargo >/dev/null 2>&1; then
  # shellcheck disable=SC1090
  . "$HOME/.cargo/env"
fi
command -v cargo >/dev/null 2>&1 || die "cargo not found (checked ~/.cargo/bin and PATH); install Rust (rustup) on the rig"
command -v rustc >/dev/null 2>&1 || die "rustc not found (checked ~/.cargo/bin and PATH)"

GCC_WRAPPER=""
if command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1; then
  CC_PATH="$(command -v cc 2>/dev/null || command -v gcc)"
  if [[ "$CC_PATH" == /nix/store/* || "$CC_PATH" == /run/current-system/* ]]; then
    GCC_WRAPPER="$(readlink -f "$CC_PATH" 2>/dev/null || printf '%s' "$CC_PATH")"
  fi
fi

if [ -z "$GCC_WRAPPER" ]; then
  for cand in /nix/store/*-gcc-wrapper-*/bin/cc; do
    [ -x "$cand" ] || continue
    if "$cand" --version >/dev/null 2>&1; then
      GCC_WRAPPER="$cand"
      break
    fi
  done
fi
if [ -z "$GCC_WRAPPER" ] && command -v nix >/dev/null 2>&1; then
  info "No gcc wrapper in /nix/store paths; asking nix for one"
  NIX_GCC_OUT="$(run_timeout 120 nix build --no-link --print-out-paths nixpkgs#stdenv.cc 2>/dev/null | tail -n1 || true)"
  if [ -n "$NIX_GCC_OUT" ] && [ -x "$NIX_GCC_OUT/bin/cc" ]; then
    GCC_WRAPPER="$NIX_GCC_OUT/bin/cc"
  elif [ -n "$NIX_GCC_OUT" ] && [ -x "$NIX_GCC_OUT/bin/gcc" ]; then
    GCC_WRAPPER="$NIX_GCC_OUT/bin/gcc"
  fi
fi

if [ -n "$GCC_WRAPPER" ]; then
  GCC_BIN_DIR="$(dirname "$GCC_WRAPPER")"
  case ":$PATH:" in
    *":$GCC_BIN_DIR:"*) ;;
    *) export PATH="$GCC_BIN_DIR:$PATH" ;;
  esac
  export CC="${CC:-$GCC_WRAPPER}"
  info "Using gcc/cc wrapper: $GCC_WRAPPER"
else
  warn "no NixOS gcc wrapper found; relying on existing PATH toolchain"
fi

# ── 3. Runtime lib dir (libstdc++.so.6 for prebuilt C++ modules) ──────────
PREFER_GCC_VER=""
if [ -n "$GCC_WRAPPER" ]; then
  PREFER_GCC_VER="$(printf '%s\n' "$GCC_WRAPPER" | sed -n 's/.*-gcc-wrapper-\([0-9][0-9.]*\).*/\1/p')"
fi

find_lib_dir() {
  local ver="$1" d
  if [ -n "$ver" ]; then
    for d in /nix/store/*-gcc-"$ver"-lib/lib; do
      if [ -e "$d/libstdc++.so.6" ] && [ -e "$d/libgcc_s.so.1" ]; then
        printf '%s\n' "$d"
        return 0
      fi
    done
  fi
  for d in /nix/store/*-gcc-*-lib/lib; do
    if [ -e "$d/libstdc++.so.6" ]; then
      printf '%s\n' "$d"
      return 0
    fi
  done
  return 1
}

LIB_DIR="$(find_lib_dir "$PREFER_GCC_VER" || true)"
if [ -z "$LIB_DIR" ]; then
  die "could not find a Nix runtime lib dir with libstdc++.so.6 under /nix/store/*-gcc-*-lib/lib (prebuilt TTS needs libstdc++/libgcc at runtime)"
fi
info "Runtime lib dir: $LIB_DIR"

# ── 4. Build release node + TTS when missing/stale ────────────────────────
NODE_BIN="$REPO/cockatiel_engine-rs/target/release/cockatiel-node"
TTS_BIN="$REPO/modules/cockatiel_module-tts-rs/target/release/cockatiel_tts_rs"

needs_build() {
  local bin="$1"; shift
  [ -x "$bin" ] || return 0
  local input
  for input in "$@"; do
    [ -e "$input" ] || continue
    if [ -d "$input" ]; then
      if [ -n "$(find "$input" -type f -newer "$bin" -print -quit 2>/dev/null || true)" ]; then
        return 0
      fi
    elif [ "$input" -nt "$bin" ]; then
      return 0
    fi
  done
  return 1
}

if needs_build "$NODE_BIN" \
    "$REPO/cockatiel_engine-rs/node/src" \
    "$REPO/cockatiel_engine-rs/node/Cargo.toml" \
    "$REPO/cockatiel_engine-rs/src" \
    "$REPO/cockatiel_engine-rs/Cargo.toml" \
    "$REPO/cockatiel_engine-rs/Cargo.lock" \
    "$REPO/cockatiel_engine-rs/build.rs" \
    "$REPO/cockatiel_lib/rust/cockatiel-proto/src"; then
  info "Building cockatiel-node (release)"
  if ! cargo build --release -p cockatiel-node --manifest-path "$REPO/cockatiel_engine-rs/Cargo.toml"; then
    die "failed to build cockatiel-node. Check Rust toolchain / gcc wrapper / network access for crates, then rerun."
  fi
else
  info "cockatiel-node up to date (skipping build)"
fi
[ -x "$NODE_BIN" ] || die "cockatiel-node binary missing after build: $NODE_BIN"

if needs_build "$TTS_BIN" \
    "$REPO/modules/cockatiel_module-tts-rs/src" \
    "$REPO/modules/cockatiel_module-tts-rs/Cargo.toml" \
    "$REPO/modules/cockatiel_module-tts-rs/Cargo.lock" \
    "$REPO/modules/cockatiel_module-tts-rs/build.rs" \
    "$REPO/cockatiel_lib/rust/cockatiel-client/src"; then
  info "Building TTS module (release)"
  if ! cargo build --release --manifest-path "$REPO/modules/cockatiel_module-tts-rs/Cargo.toml"; then
    die "failed to build cockatiel_tts_rs. Check Rust toolchain / gcc wrapper / network access for crates, then rerun."
  fi
else
  info "TTS module up to date (skipping build)"
fi
[ -x "$TTS_BIN" ] || die "TTS binary missing after build: $TTS_BIN"

# ── 5. Per-user env file (0600), listen-only mode ─────────────────────────
ENV_FILE="$HOME/.config/cockatiel-node.env"
UNIT_FILE="$HOME/.config/systemd/user/cockatiel-node.service"
: "${GCC_BIN_DIR:=/run/current-system/sw/bin}"
: "${GCC_WRAPPER:=cc}"
mkdir -p "$HOME/.config" "$HOME/.config/systemd/user" "$DATA_DIR"

if [ "$RESET" -eq 1 ]; then
  if [ -e "$DATA_DIR/pinned_engine_fingerprint" ]; then
    rm -f "$DATA_DIR/pinned_engine_fingerprint"
    info "Cleared stale pinned engine fingerprint ($DATA_DIR/pinned_engine_fingerprint)"
  else
    info "--reset: no pinned fingerprint present"
  fi
fi

ENV_TMP="$(mktemp "$ENV_FILE.tmp.XXXXXX")"
TMP_FILES+=("$ENV_TMP")
cat > "$ENV_TMP" <<EOF
COCKATIEL_NODE_LISTEN=0.0.0.0:${PORT}
COCKATIEL_NODE_DATA_DIR=${DATA_DIR}
COCKATIEL_MODULE_PATHS=${REPO}/modules
COCKATIEL_NODE_NAME=${NODE_NAME}
EOF
chmod 600 "$ENV_TMP"
mv -f "$ENV_TMP" "$ENV_FILE"
info "Wrote $ENV_FILE (0600): listen 0.0.0.0:${PORT}, data ${DATA_DIR}, modules ${REPO}/modules, name ${NODE_NAME}"

# ── 6. systemd user unit ──────────────────────────────────────────────────
if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
  warn "systemd user bus not available on this host"
  printf '\nEnvironment file written to %s. Run the node manually with:\n' "$ENV_FILE"
  printf '  set -a; . "%s"; set +a\n' "$ENV_FILE"
  printf '  LD_LIBRARY_PATH="%s" exec "%s"\n' "$LIB_DIR" "$NODE_BIN"
  printf 'Then verify it is listening on port %s.\n' "$PORT"
  exit 1
fi

UNIT_TMP="$(mktemp "$UNIT_FILE.tmp.XXXXXX")"
TMP_FILES+=("$UNIT_TMP")
cat > "$UNIT_TMP" <<EOF
[Unit]
Description=Cockatiel placement node (${NODE_NAME})
Wants=network-online.target
After=network-online.target tailscaled.service

[Service]
Type=simple
ExecStart=${NODE_BIN}
EnvironmentFile=${ENV_FILE}
Environment=LD_LIBRARY_PATH=${LIB_DIR}
Environment=PATH=${GCC_BIN_DIR:-/run/current-system/sw/bin}:${HOME}/.cargo/bin:/run/current-system/sw/bin:/run/wrappers/bin:/usr/bin:/bin
Environment=CC=${GCC_WRAPPER:-cc}
Environment=RUST_LOG=info
Restart=always
RestartSec=5
WorkingDirectory=${REPO}

[Install]
WantedBy=default.target
EOF
chmod 644 "$UNIT_TMP"
mv -f "$UNIT_TMP" "$UNIT_FILE"
info "Installed $UNIT_FILE"

if command -v loginctl >/dev/null 2>&1; then
  run_timeout 15 loginctl enable-linger "$(id -un)" >/dev/null 2>&1 \
    || warn "could not enable linger for $(id -un) (service may stop at logout)"
fi

info "Reloading and restarting cockatiel-node.service"
systemctl --user daemon-reload
systemctl --user enable cockatiel-node.service >/dev/null 2>&1 || warn "could not enable cockatiel-node.service"
systemctl --user restart cockatiel-node.service

listener_on_port() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]${port}$"
    return $?
  fi
  (exec 3<>"/dev/tcp/127.0.0.1/${port}") >/dev/null 2>&1
}

READY=0
for _ in $(seq 1 60); do
  if listener_on_port "$PORT"; then
    READY=1
    break
  fi
  sleep 0.5
done

if [ "$READY" -ne 1 ]; then
  warn "cockatiel-node did not start listening on port $PORT"
  systemctl --user --no-pager --full status cockatiel-node.service || true
  printf '\n--- recent logs ---\n' >&2
  journalctl --user -u cockatiel-node.service -n 100 --no-pager 2>&1 || true
  exit 1
fi

info "cockatiel-node is listening on 0.0.0.0:${PORT} (healthy)"
systemctl --user --no-pager --full status cockatiel-node.service || true
if command -v ss >/dev/null 2>&1; then
  printf '\nListener:\n'
  ss -ltnH 2>/dev/null | grep -E "[:.]${PORT}[[:space:]]" || true
fi
printf '\nView logs:   journalctl --user -u cockatiel-node -f\n'
printf 'Stop:        systemctl --user stop cockatiel-node\n'
NODE_FP="$(COCKATIEL_NODE_DATA_DIR="$DATA_DIR" COCKATIEL_NODE_LISTEN=127.0.0.1:0 "$NODE_BIN" --fingerprint 2>/dev/null || true)"
if [ -n "$NODE_FP" ]; then
  printf 'Node TLS fingerprint: %s\n' "$NODE_FP"
fi
printf 'Engine next step: run scripts/prep-remote.sh, start the engine, then connect to this rig on port %s.\n' "$PORT"
