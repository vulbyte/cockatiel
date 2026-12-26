#!/usr/bin/env bash
#
# prep-remote.sh — prepare the engine config BEFORE starting the engine for
# remote-module (cockatiel-node listen mode) use.
#
# Edits (atomically, with a backup when changed):
#   * cockatiel_engine-rs/dev-config.json  (with --dev) or config.json
#       node_port          -> a free, non-conflicting port (starts at 9736)
#       node_advertise_ip  -> reachable IP for remote modules (Tailscale first)
#   * cockatiel_engine-rs/.env (created 0600 if missing)
#       COCKATIEL_BIND_IP=0.0.0.0 (unless already a specific non-loopback IP)
#       COCKATIEL_ADVERTISE_IP=<same detected IP>
#
# It deliberately does NOT touch module_placements, nodes.json, or any node
# registry. Safe to rerun: unchanged values are left alone, writes are atomic.
#
# Usage:
#   scripts/prep-remote.sh [--dev] [--advertise-ip <ip>]
#
# Advertise IP precedence: --advertise-ip / COCKATIEL_ADVERTISE_IP,
# tailscale ip -4, then the first non-loopback local IPv4 address.

set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -P "$SCRIPT_DIR/.." && pwd)"
ENGINE_DIR="$REPO_ROOT/cockatiel_engine-rs"

DEV=0
ADVERTISE_IP="${COCKATIEL_ADVERTISE_IP:-}"

usage() {
  sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() { printf 'prep-remote: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dev|-d) DEV=1 ;;
    --advertise-ip)
      [ $# -ge 2 ] || die "--advertise-ip requires an IP address"
      ADVERTISE_IP="$2"
      shift
      ;;
    --advertise-ip=*) ADVERTISE_IP="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument '$1' (try --help)" ;;
  esac
  shift
done

CONFIG="$ENGINE_DIR/config.json"
if [ "$DEV" -eq 1 ]; then
  CONFIG="$ENGINE_DIR/dev-config.json"
fi
ENV_FILE="$ENGINE_DIR/.env"

[ -f "$CONFIG" ] || die "config not found: $CONFIG (start the engine once to create it, or use --dev for dev-config.json)"
command -v python3 >/dev/null 2>&1 || die "python3 is required to edit JSON config safely"

is_ipv4() {
  local ip="$1"
  [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  local octet
  IFS=. read -r -a octets <<<"$ip"
  for octet in "${octets[@]}"; do
    [ "$octet" -ge 0 ] 2>/dev/null && [ "$octet" -le 255 ] || return 1
  done
  return 0
}

detect_advertise_ip() {
  local ip=""
  if [ -n "$ADVERTISE_IP" ]; then
    printf '%s\n' "$ADVERTISE_IP"
    return 0
  fi

  if command -v tailscale >/dev/null 2>&1; then
    ip="$(tailscale ip -4 2>/dev/null | head -n1 | tr -d '\r[:space:]' || true)"
    if is_ipv4 "$ip"; then
      printf '%s\n' "$ip"
      return 0
    fi
  fi

  if command -v ip >/dev/null 2>&1; then
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="src") {print $(i+1); exit}}' || true)"
    if is_ipv4 "$ip" && [[ ! "$ip" =~ ^127\. ]]; then
      printf '%s\n' "$ip"
      return 0
    fi
    ip="$(ip -4 -o addr show scope global 2>/dev/null | awk '{split($4,a,"/"); if (a[1] !~ /^127\./) {print a[1]; exit}}' || true)"
    if is_ipv4 "$ip"; then
      printf '%s\n' "$ip"
      return 0
    fi
  fi

  if command -v ifconfig >/dev/null 2>&1; then
    ip="$(ifconfig 2>/dev/null | awk '/inet / {for (i=1; i<=NF; i++) if ($i=="inet") {v=$(i+1); sub(/^addr:/,"",v); if (v !~ /^127\./) {print v; exit}}}' || true)"
    if is_ipv4 "$ip"; then
      printf '%s\n' "$ip"
      return 0
    fi
  fi

  if command -v hostname >/dev/null 2>&1; then
    ip="$(hostname -I 2>/dev/null | tr ' ' '\n' | awk '/^[0-9]+\./ && !/^127\./ {print; exit}' || true)"
    if is_ipv4 "$ip"; then
      printf '%s\n' "$ip"
      return 0
    fi
  fi

  return 1
}

if ! ADVERTISE_IP="$(detect_advertise_ip)" || [ -z "$ADVERTISE_IP" ]; then
  die "could not detect a reachable advertise IP (pass --advertise-ip <ip>)"
fi
is_ipv4 "$ADVERTISE_IP" || die "invalid advertise IP: $ADVERTISE_IP"
printf 'Advertise IP: %s%s\n' "$ADVERTISE_IP" "$( [ -n "${COCKATIEL_ADVERTISE_IP:-}" ] && printf ' (env)' || true )"

python3 - "$CONFIG" "$ENV_FILE" "$ADVERTISE_IP" <<'PY'
import json
import os
import re
import socket
import sys
import tempfile

config_path, env_path, advertise_ip = sys.argv[1:4]

with open(config_path, "r", encoding="utf-8") as f:
    config = json.load(f)
if not isinstance(config, dict):
    raise SystemExit(f"prep-remote: config is not a JSON object: {config_path}")

# --- .env parsing (needed for USER_DB_PORT reservation) -------------------
def parse_env(path):
    entries = []
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                entries.append(line.rstrip("\n"))
    return entries

env_lines = parse_env(env_path)
env_active = {}
for line in env_lines:
    m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
    if m:
        env_active.setdefault(m.group(1), m.group(2))

def env_port(name):
    raw = env_active.get(name, "").strip().strip('"').strip("'")
    try:
        p = int(raw)
        return p if 1 <= p <= 65535 else None
    except ValueError:
        return None

# --- choose a free node_port ---------------------------------------------
reserved = {
    "web-chat": 9735,
    "avatar": 9740,
    "web-control-ws": 9737,
    "web-control-http": 9738,
}
reserved_port_nums = set(reserved.values())
engine_port = config.get("port")
if isinstance(engine_port, int):
    reserved_port_nums.add(engine_port)
user_db_port = env_port("USER_DB_PORT")
if user_db_port is not None:
    reserved_port_nums.add(user_db_port)

def collect_ints(value, out):
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if 1 <= value <= 65535:
            out.add(value)
    elif isinstance(value, dict):
        for v in value.values():
            collect_ints(v, out)
    elif isinstance(value, list):
        for v in value:
            collect_ints(v, out)

module_ports = set()
if "module_ports" in config:
    collect_ints(config["module_ports"], module_ports)
reserved_port_nums.update(module_ports)

def bindable(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()

old_node_port = config.get("node_port")
chosen = None
# Keep an already-valid node_port on rerun when it is still safe/free.
if isinstance(old_node_port, int) and 1 <= old_node_port <= 65535:
    if old_node_port not in reserved_port_nums and bindable(old_node_port):
        chosen = old_node_port
if chosen is None:
    start = 9736
    for port in range(start, 65536):
        if port in reserved_port_nums:
            continue
        if bindable(port):
            chosen = port
            break
if chosen is None:
    raise SystemExit("prep-remote: no free TCP port found for node_port")

# --- config update (atomic + backup) -------------------------------------
config_old = config.get("node_port"), config.get("node_advertise_ip")
config_changed = config_old != (chosen, advertise_ip)
if config_changed:
    backup = f"{config_path}.prep-remote.bak"
    with open(config_path, "rb") as src, open(backup, "wb") as dst:
        dst.write(src.read())
    os.chmod(backup, os.stat(config_path).st_mode & 0o777)
    config["node_port"] = chosen
    config["node_advertise_ip"] = advertise_ip
    payload = json.dumps(config, indent=2, sort_keys=True) + "\n"
    mode = os.stat(config_path).st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=".prep-remote-", dir=os.path.dirname(config_path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.chmod(tmp, mode or 0o600)
        os.replace(tmp, config_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

# --- .env update (atomic, create 0600) -----------------------------------
def is_loopback_or_wildcard(value):
    v = value.strip().strip('"').strip("'").lower()
    return v in ("", "0.0.0.0", "::", "localhost", "127.0.0.1", "::1") or v.startswith("127.")

existing_bind = env_active.get("COCKATIEL_BIND_IP", "")
if existing_bind and not is_loopback_or_wildcard(existing_bind):
    bind_ip = existing_bind.strip().strip('"').strip("'")
    bind_note = "preserved specific non-loopback bind IP"
else:
    bind_ip = "0.0.0.0"
    bind_note = "set to 0.0.0.0 for remote reachability"

managed = {
    "COCKATIEL_BIND_IP": bind_ip,
    "COCKATIEL_ADVERTISE_IP": advertise_ip,
}
new_lines = []
seen = set()
for line in env_lines:
    m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
    if m and m.group(1) in managed:
        key = m.group(1)
        if key in seen:
            continue
        seen.add(key)
        new_lines.append(f"{key}={managed[key]}")
    else:
        new_lines.append(line)
for key, value in managed.items():
    if key not in seen:
        new_lines.append(f"{key}={value}")
while new_lines and new_lines[-1] == "":
    new_lines.pop()
env_payload = "\n".join(new_lines) + "\n"
old_env_text = open(env_path, "r", encoding="utf-8").read() if os.path.exists(env_path) else None
env_changed = old_env_text != env_payload
if env_changed:
    if old_env_text is not None:
        backup = f"{env_path}.prep-remote.bak"
        with open(backup, "w", encoding="utf-8") as bf:
            bf.write(old_env_text)
        os.chmod(backup, 0o600)
    fd, tmp = tempfile.mkstemp(prefix=".env-prep-remote-", dir=os.path.dirname(env_path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(env_payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, env_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
else:
    os.chmod(env_path, 0o600)

placements = config.get("module_placements") or {}
print(f"Config: {config_path}")
print(f"  node_port: {chosen}" + (f" (was {old_node_port})" if config_changed else " (unchanged)"))
print(f"  node_advertise_ip: {advertise_ip}")
print(f"Env file: {env_path} (0600)")
print(f"  COCKATIEL_BIND_IP={bind_ip} ({bind_note})")
print(f"  COCKATIEL_ADVERTISE_IP={advertise_ip}")
if reserved_port_nums:
    printed = []
    if engine_port:
        printed.append(f"engine={engine_port}")
    for name, port in reserved.items():
        printed.append(f"{name}={port}")
    if user_db_port is not None:
        printed.append(f"user-db={user_db_port}")
    if module_ports:
        printed.append("module_ports=" + ",".join(str(p) for p in sorted(module_ports)))
    print("Avoided ports: " + ", ".join(printed))
if placements:
    print("Preserved module_placements: " + ", ".join(f"{k}->{v}" for k, v in sorted(placements.items())))
print("module_placements / node registry untouched.")
PY

printf 'prep-remote: done (start the engine after this script)\n'
