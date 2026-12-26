#!/usr/bin/env python3
"""End-to-end verification: a REMOTE TTS module on a cockatiel-node renders
`!tts hello`, returns the WAV to the engine, and the engine persists it in the
timeline DB (data_blob + flags `audio_type=audio/wav`).

The script is self-contained (Python 3 standard library only). It creates a
throwaway temp tree, starts a temp user-db, temp engine (cwd = temp/engine,
config = temp/config.json), a temp cockatiel-node, and the prebuilt
test-input adapter, then sends `!tts hello` and verifies the DB row + WAV.

Nothing in the live dev stack (ports 9734/9735, repo config/data/logs) is
touched: all ports are ephemeral, all state lives under the temp dir, and
listeners on 9734/9735 are checked to be unchanged at the end.

Local run (default, reverse/outbound node mode):

    scripts/e2e-remote-tts.py [--keep-temp] [--timeout 120]

Primary flow (node LISTENS; engine dials it via the `node_connect` control query
from a local Python control-surface client; no node token/engine cert config on
the node; auto-places tts-rs and starts it immediately):

    scripts/e2e-remote-tts.py --primary-listen [--keep-temp] [--timeout 120]

Primary flow with a remote listening node (node binds 0.0.0.0:<ephemeral>; the
engine dials --node-host, default derived from --node-ssh if it contains a
host, so pass --node-host explicitly for SSH config aliases):

    scripts/e2e-remote-tts.py --primary-listen --node-ssh streamer@rig \
        --node-host 100.64.0.10 --advertise-ip 100.64.0.10 \
        [--node-repo '~/cockatiel'] [--node-module-paths '~/cockatiel/modules'] \
        [--tts-model '/abs/path/on/rig/...'] [--ssh-port 22] [--ssh-identity ...]

Reverse-mode remote-node run (engine + temp user-db + test-input run here; node
+ TTS run on the stream rig over SSH):

    scripts/e2e-remote-tts.py \
        --node-ssh streamer@rig \
        --advertise-ip 100.64.0.10            # IP the rig can reach this host on
        [--bind-ip 0.0.0.0]                   # engine bind (default 0.0.0.0 in remote mode)
        [--node-repo '~/cockatiel']           # synced repo on the rig
        [--node-bin '~/cockatiel/cockatiel_engine-rs/target/release/cockatiel-node']
        [--node-module-paths '~/cockatiel/modules']
        [--tts-model '/abs/path/on/rig/modules/cockatiel_module-tts-rs/voices/vits-piper-en_US-libritts_r-medium']
        [--ssh-port 22] [--ssh-identity ~/.ssh/id_ed25519]

Remote prerequisites:
  * SSH key login to the rig; the rig's repo has the release `cockatiel-node`
    and `modules/cockatiel_module-tts-rs/target/release/cockatiel_tts_rs`, and
    the TTS model voices cache (default model listed above).
  * The rig can reach `--advertise-ip` on the (ephemeral) module port and node
    port; `--bind-ip` lets the local engine accept those connections.
  * Engine cert is copied to the rig's temp dir by this script.

Environment overrides (also accepted as flags):
  COCKATIEL_E2E_REPO_ROOT, COCKATIEL_E2E_ENGINE_BIN, COCKATIEL_E2E_NODE_BIN,
  COCKATIEL_E2E_TTS_BIN, COCKATIEL_E2E_TTS_MODEL, COCKATIEL_E2E_TTS_MODULE_DIR,
  COCKATIEL_E2E_USERDB_BIN, COCKATIEL_E2E_TEST_INPUT_BIN,
  COCKATIEL_E2E_NODE_SSH, COCKATIEL_E2E_NODE_REPO, COCKATIEL_E2E_NODE_BIN_REMOTE,
  COCKATIEL_E2E_NODE_MODULE_PATHS, COCKATIEL_E2E_ADVERTISE_IP,
  COCKATIEL_E2E_BIND_IP, COCKATIEL_E2E_TIMEOUT, COCKATIEL_E2E_KEEP_TEMP,
  COCKATIEL_E2E_PRIMARY_LISTEN, COCKATIEL_E2E_NODE_HOST.
"""

import argparse
import base64
import hashlib
import hmac
import io
import json
import os
import shlex
import shutil
import signal
import ssl
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path

USER_UUID = "00000000-0000-7000-8000-0000000000bb"
TEST_INPUT_UUID = "00000000-0000-7000-8000-0000000000cc"
NODE_ID = "00000000-0000-7000-8000-0000000000e2"
TTS_MODEL_STEM = "vits-piper-en_US-libritts_r-medium"
DEFAULT_LIVE_PORTS = (9734, 9735)


def env(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


def free_port(exclude=()):
    for _ in range(100):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        if p not in exclude:
            return p
    raise RuntimeError("could not allocate a free port")


def tcp_open(host, port, timeout=0.2):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def wait_until(pred, timeout, interval=0.2, desc="condition"):
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            res = pred()
            if res:
                return res
        except Exception as e:  # keep polling; caller gets timeout details
            last_err = e
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout}s waiting for {desc}" + (f" (last error: {last_err})" if last_err else ""))


def read_text(path):
    try:
        return path.read_text(errors="replace")
    except FileNotFoundError:
        return ""


def mint_jwt(secret, sub, name, ttl=3600):
    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    header = b64(json.dumps({"typ": "JWT", "alg": "HS256"}, separators=(",", ":")).encode())
    now = int(time.time())
    claims = b64(json.dumps({"sub": sub, "name": name, "iat": now, "exp": now + ttl}, separators=(",", ":")).encode())
    sig = b64(hmac.new(secret.encode(), f"{header}.{claims}".encode(), hashlib.sha256).digest())
    return f"{header}.{claims}.{sig}"


def listener_pids(port):
    try:
        out = subprocess.check_output(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return {int(x) for x in out.split() if x.strip().isdigit()}
    except Exception:
        return set()


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parse_wav_header(blob):
    if len(blob) < 12 or blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise AssertionError(f"not a RIFF/WAVE blob (head={blob[:16]!r})")
    try:
        with wave.open(io.BytesIO(blob), "rb") as w:
            channels = w.getnchannels()
            width = w.getsampwidth()
            rate = w.getframerate()
            frames = w.getnframes()
            duration = frames / float(rate) if rate else 0.0
            return {
                "channels": channels,
                "sample_width_bytes": width,
                "sample_rate": rate,
                "frames": frames,
                "duration_secs": duration,
            }
    except Exception as e:
        raise AssertionError(f"WAV could not be decoded: {e}")


def snapshot_rows(db_path, snap_dir):
    """Read timeline rows from a file snapshot (turso holds the live DB locked)."""
    snap_dir.mkdir(parents=True, exist_ok=True)
    for old in snap_dir.glob("timeline.db*"):
        old.unlink()
    copied = False
    for suffix in ("", "-wal", "-shm", "-journal"):
        src = Path(str(db_path) + suffix)
        if src.exists():
            try:
                shutil.copy2(src, snap_dir / ("timeline.db" + suffix))
                copied = copied or suffix == ""
            except FileNotFoundError:
                pass
    if not copied:
        return None
    conn = sqlite3.connect(str(snap_dir / "timeline.db"), timeout=1.0)
    try:
        return conn.execute(
            "SELECT hex(uuid7), raw_message, processed_message, pipeline_status, "
            "flags, error_message, length(data_blob), data_blob "
            "FROM timeline_events WHERE raw_message LIKE '%!tts hello%' "
            "ORDER BY persisted_at DESC"
        ).fetchall()
    finally:
        conn.close()



def uuid7ish():
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    raw = bytearray(ms.to_bytes(6, "big") + os.urandom(10))
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def load_proto_pb2(repo, temp):
    protoc = shutil.which("protoc") or "/opt/homebrew/bin/protoc"
    if not Path(protoc).is_file():
        raise RuntimeError("protoc not found; needed to generate cockatiel_protobuf_pb2.py")
    proto = repo / "cockatiel_lib/cockatiel_protobuf.proto"
    subprocess.run(
        [protoc, "-I", str(repo / "cockatiel_lib"), f"--python_out={temp}", str(proto)],
        check=True,
    )
    sys.path.insert(0, str(temp))
    try:
        import google.protobuf.runtime_version as rv

        rv.ValidateProtobufRuntimeVersion = lambda *a, **k: None
    except Exception:
        pass
    import cockatiel_protobuf_pb2

    return cockatiel_protobuf_pb2


class EngineControlClient:
    """Minimal cockatiel-tui control-surface client for the primary e2e flow."""

    def __init__(self, pb, host, port, cert_path, pin, timeout=15.0):
        from websockets.sync.client import connect

        self.pb = pb
        self.pin = int(pin)
        self.module_name = "cockatiel-tui"
        self.auth_token = ""
        self.assigned = ""
        self.logs = []
        self.prompts = []
        ctx = ssl.create_default_context(cafile=str(cert_path))
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        self.ws = connect(
            f"wss://{host}:{port}",
            ssl=ctx,
            server_hostname="localhost",
            open_timeout=timeout,
            max_size=None,
            proxy=None,
        )

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

    def _send(self, container):
        self.ws.send(container.SerializeToString())

    def _recv(self, timeout):
        try:
            raw = self.ws.recv(timeout=timeout)
        except TimeoutError:
            raise
        if isinstance(raw, str):
            return None
        c = self.pb.ContainerForModule()
        c.ParseFromString(raw)
        return c

    def _handle_aux(self, c):
        which = c.WhichOneof("payload")
        if which == "log":
            self.logs.append(c.log.log)
            return True
        if which == "prompt":
            p = c.prompt
            self.prompts.append({
                "prompt": p.prompt,
                "details": p.details,
                "origin": p.origin,
                "origin_uuid7": p.origin_uuid7,
            })
            return True
        if which == "auth_verify":
            if self.assigned:
                self._send(self.pb.ContainerForEngine(
                    version=3,
                    auth_token=self.auth_token,
                    module_name=self.module_name,
                    module_instance_uuid7=self.assigned,
                    auth_verify=self.pb.AuthVerify(cur_auth=self.auth_token),
                ))
            return True
        return False

    def handshake(self, timeout=15.0):
        pb = self.pb
        inst = uuid7ish()
        req = pb.ContainerForEngine(
            version=3,
            auth_token="",
            module_name=self.module_name,
            module_instance_uuid7=inst,
            connection_request=pb.ConnectionRequest(
                pin=self.pin,
                process_position=4,
                priority=100,
                module_instance_uuid7=inst,
            ),
        )
        self._send(req)
        deadline = time.time() + timeout
        while time.time() < deadline:
            c = self._recv(max(0.05, deadline - time.time()))
            if c is None:
                continue
            if c.WhichOneof("payload") == "connection_request_return":
                ret = c.connection_request_return
                if not ret.module_instance_uuid7:
                    raise RuntimeError("engine rejected cockatiel-tui handshake (empty UUID)")
                self.auth_token = c.auth_token
                self.assigned = ret.module_instance_uuid7
                return
            if c.WhichOneof("payload") == "log":
                self.logs.append(c.log.log)
        raise TimeoutError(f"no ConnectionRequestReturn from engine; prompts={self.prompts}")

    def query(self, query_id, sql, timeout=30.0):
        pb = self.pb
        self._send(pb.ContainerForEngine(
            version=3,
            auth_token=self.auth_token,
            module_name=self.module_name,
            module_instance_uuid7=self.assigned,
            database_query=pb.DatabaseQuery(query_id=query_id, sql=sql, params=[]),
        ))
        deadline = time.time() + timeout
        while time.time() < deadline:
            c = self._recv(max(0.05, deadline - time.time()))
            if c is None:
                continue
            if self._handle_aux(c):
                continue
            if c.WhichOneof("payload") == "database_query_result":
                res = c.database_query_result
                if res.query_id != query_id:
                    continue
                text = res.result_blob.decode("utf-8", "replace")
                try:
                    parsed = json.loads(text) if text else None
                except json.JSONDecodeError:
                    parsed = text
                return res.success, parsed, res.error
        raise TimeoutError(
            f"no DatabaseQueryResult for {query_id}; prompts={self.prompts}; logs={self.logs[-5:]}"
        )

def main():
    repo_default = Path(__file__).resolve().parent.parent
    repo = Path(env("COCKATIEL_E2E_REPO_ROOT", str(repo_default))).resolve()

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--timeout", type=float, default=float(env("COCKATIEL_E2E_TIMEOUT", "120")))
    p.add_argument("--keep-temp", action="store_true", default=env("COCKATIEL_E2E_KEEP_TEMP") in ("1", "true", "yes"))
    p.add_argument("--engine-bin", default=env("COCKATIEL_E2E_ENGINE_BIN", str(repo / "cockatiel_engine-rs/target/release/cockatiel-engine-rs")))
    p.add_argument("--node-bin", default=env("COCKATIEL_E2E_NODE_BIN", str(repo / "cockatiel_engine-rs/target/release/cockatiel-node")))
    p.add_argument("--tts-bin", default=env("COCKATIEL_E2E_TTS_BIN", str(repo / "modules/cockatiel_module-tts-rs/target/release/cockatiel_tts_rs")))
    p.add_argument("--tts-module-dir", default=env("COCKATIEL_E2E_TTS_MODULE_DIR", str(repo / "modules/cockatiel_module-tts-rs")))
    p.add_argument("--tts-model", default=env("COCKATIEL_E2E_TTS_MODEL"))
    p.add_argument("--userdb-bin", default=env("COCKATIEL_E2E_USERDB_BIN", str(repo / "cockatiel_engine-rs/modules/cockatiel_user_database-rs/target/release/cockatiel-user-database")))
    p.add_argument("--test-input-bin", default=env("COCKATIEL_E2E_TEST_INPUT_BIN", str(repo / "modules/cockatiel_module-test_input-rs/target/release/cockatiel-test-input")))
    p.add_argument("--primary-listen", action="store_true", default=env("COCKATIEL_E2E_PRIMARY_LISTEN") in ("1", "true", "yes"), help="primary flow: node listens, engine dials it via node_connect")
    p.add_argument("--node-host", default=env("COCKATIEL_E2E_NODE_HOST"), help="host the engine dials in primary remote mode (default: derived from --node-ssh)")
    p.add_argument("--node-ssh", default=env("COCKATIEL_E2E_NODE_SSH"))
    p.add_argument("--node-repo", default=env("COCKATIEL_E2E_NODE_REPO"))
    p.add_argument("--node-bin-remote", default=env("COCKATIEL_E2E_NODE_BIN_REMOTE"))
    p.add_argument("--node-module-paths", default=env("COCKATIEL_E2E_NODE_MODULE_PATHS"))
    p.add_argument("--advertise-ip", default=env("COCKATIEL_E2E_ADVERTISE_IP"))
    p.add_argument("--bind-ip", default=env("COCKATIEL_E2E_BIND_IP"))
    p.add_argument("--ssh-port", default=env("COCKATIEL_E2E_SSH_PORT"))
    p.add_argument("--ssh-identity", default=env("COCKATIEL_E2E_SSH_IDENTITY"))
    p.add_argument("--node-ld-library-path", default=env("COCKATIEL_E2E_NODE_LD_LIBRARY_PATH"), help="optional LD_LIBRARY_PATH for the remote node process (NixOS runtime libs for prebuilt TTS)")
    p.add_argument("--skip-live-check", action="store_true")
    args = p.parse_args()

    remote = bool(args.node_ssh)
    primary = bool(args.primary_listen)
    if remote and not args.advertise_ip:
        p.error("remote mode requires --advertise-ip (or COCKATIEL_E2E_ADVERTISE_IP): the IP the remote node/module can reach this engine on")
    advertise_ip = args.advertise_ip or "127.0.0.1"
    bind_ip = args.bind_ip or ("0.0.0.0" if remote else "127.0.0.1")
    connect_host = "127.0.0.1" if bind_ip in ("0.0.0.0", "::", "") else bind_ip
    node_host = args.node_host
    if primary and not node_host:
        if remote:
            node_host = args.node_ssh.split("@")[-1].strip()
        else:
            node_host = "127.0.0.1"
    tts_model = args.tts_model

    # Resolve remote node paths/defaults once (and verify ssh works).
    ssh_base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if args.ssh_port:
        ssh_base += ["-p", str(args.ssh_port)]
    if args.ssh_identity:
        ssh_base += ["-i", str(Path(args.ssh_identity).expanduser())]

    def ssh_run(host, command, capture=True):
        cp = subprocess.run(ssh_base + [host, command], text=True, capture_output=capture)
        if cp.returncode != 0:
            err = cp.stderr if capture else ""
            raise RuntimeError(f"ssh {host} failed ({cp.returncode}): {command}\n{err}")
        return cp.stdout if capture else ""

    remote_tmp = None
    remote_node_pidfile = None
    remote_repo = None
    remote_data = None
    if remote:
        try:
            home = ssh_run(args.node_ssh, "printf %s \"$HOME\"").strip()
        except Exception as e:
            eprint(f"E2E REMOTE TTS: FAIL: cannot reach remote node via ssh: {e}")
            return 2
        remote_repo = (args.node_repo or f"{home}/cockatiel").rstrip("/")
        node_bin_remote = args.node_bin_remote or f"{remote_repo}/cockatiel_engine-rs/target/release/cockatiel-node"
        node_module_paths = args.node_module_paths or f"{remote_repo}/modules"
        if not args.tts_model:
            tts_model = f"{remote_repo}/modules/cockatiel_module-tts-rs/voices/{TTS_MODEL_STEM}"
        print(f"remote node: {args.node_ssh} repo={remote_repo} model={tts_model}", flush=True)
    if not tts_model:
        tts_model = str(repo / "modules/cockatiel_module-tts-rs/voices" / TTS_MODEL_STEM)

    # Preconditions.
    for path in [args.engine_bin, args.node_bin, args.tts_bin, args.userdb_bin, args.test_input_bin]:
        if not Path(path).is_file():
            eprint(f"missing executable: {path}")
            eprint("build hints: cargo build --release (engine), cargo build --release -p cockatiel-node --manifest-path cockatiel_engine-rs/Cargo.toml, cargo build --release in module dirs")
            return 2
    if not remote and not Path(tts_model).is_dir():
        eprint(f"missing TTS model dir: {tts_model}")
        return 2
    if remote:
        try:
            ssh_run(args.node_ssh, f"test -x {shlex.quote(node_bin_remote)} && test -d {shlex.quote(tts_model)}")
        except Exception as e:
            eprint(f"E2E REMOTE TTS: FAIL: remote prerequisites missing: {e}")
            return 2

    live_before = {}
    if not args.skip_live_check:
        for port in DEFAULT_LIVE_PORTS:
            live_before[port] = listener_pids(port)

    started = time.time()
    temp = Path(tempfile.mkdtemp(prefix="cockatiel-e2e-remote-tts-"))
    temp = Path(os.path.realpath(temp))
    procs = {}
    log_files = {}
    node_id = NODE_ID
    engine_port = free_port(DEFAULT_LIVE_PORTS)
    node_port = free_port(DEFAULT_LIVE_PORTS + (engine_port,))
    udb_port = free_port(DEFAULT_LIVE_PORTS + (engine_port, node_port))
    node_listen_port = free_port(DEFAULT_LIVE_PORTS + (engine_port, node_port, udb_port))
    jwt_secret = "e2e-jwt-" + uuid.uuid4().hex
    node_token = "e2e-node-token-" + uuid.uuid4().hex
    udb_token = "e2e-userdb-token-" + uuid.uuid4().hex
    engine_log = temp / "logs/engine.log"
    node_log = temp / "logs/node.log"
    udb_log = temp / "logs/userdb.log"
    ti_log = temp / "logs/testinput.log"
    failure = None
    control_client = None
    node_connect_info = None
    node_connect_second_info = None
    node_fingerprint = None

    def open_log(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "w")
        log_files[path] = f
        return f

    def terminate(proc, name, timeout=5):
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def cleanup_remote_node():
        nonlocal remote_tmp
        if not remote or not remote_tmp:
            return
        try:
            cmd = "true"
            if remote_node_pidfile:
                pid_q = shlex.quote(remote_node_pidfile)
                cmd = (
                    f"if [ -f {pid_q} ]; then pid=$(cat {pid_q}); "
                    "kill -TERM \"$pid\" 2>/dev/null || true; "
                    "for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 \"$pid\" 2>/dev/null || break; sleep 0.3; done; "
                    "kill -KILL \"$pid\" 2>/dev/null || true; fi"
                )
            try:
                ssh_run(args.node_ssh, cmd, capture=False)
            except Exception as e:
                eprint(f"WARN: remote node kill failed: {e}")
            try:
                ssh_run(args.node_ssh, f"rm -rf {shlex.quote(remote_tmp)}", capture=False)
            except Exception as e:
                eprint(f"WARN: remote temp dir cleanup failed: {e}")
            remote_tmp = None
        except Exception as e:
            eprint(f"WARN: remote cleanup failed: {e}")

    try:
        for sub in ("engine", "engine-data/modules/tts-rs", "engine-data/modules/e2e-primary-tts-rs", "engine-data/modules/test-input", "node-data", "testinput", "userdb", "logs", "bin", "modules/tts-rs", "modules/test-input"):
            (temp / sub).mkdir(parents=True, exist_ok=True)

        # PATH guard so the engine's stale-process reaper can never see/kill
        # anything outside this temp run.
        for fake in ("ps", "lsof", "pgrep", "pkill"):
            f = temp / "bin" / fake
            f.write_text("#!/bin/sh\nexit 1\n")
            f.chmod(0o755)

        # Clean environment: do not inherit the live dev stack's secrets/paths.
        base_env = {k: v for k, v in os.environ.items() if not k.startswith(("COCKATIEL_", "USER_DB_"))}
        base_env["PATH"] = f"{temp / 'bin'}:{base_env.get('PATH', '/usr/bin:/bin')}"
        base_env["COCKATIEL_PIN"] = "424242"
        base_env["COCKATIEL_JWT_SECRET"] = jwt_secret
        base_env["COCKATIEL_BIND_IP"] = bind_ip
        if not primary:
            base_env["COCKATIEL_NODE_TOKEN"] = node_token
        base_env["COCKATIEL_DATA_DIR"] = str(temp / "engine-data")
        base_env["COCKATIEL_MODULE_PATHS"] = str(temp / "modules")
        base_env["COCKATIEL_ENGINE_NO_SUPERVISOR"] = "1"
        base_env["COCKATIEL_START_PAUSED"] = "0"
        base_env["USER_DB_HOST"] = "127.0.0.1"
        base_env["USER_DB_PORT"] = str(udb_port)
        base_env["USER_DB_TOKEN"] = udb_token

        # 1) temp user-db with neutral rank 0.9 so the seeded E2E user passes
        #    TTS's manifest min_rank (0.4). Backup path kept inside temp.
        (temp / "userdb/config.json").write_text(json.dumps({"neutral_rank": 0.9}))
        udb_env = dict(base_env)
        udb_env.update({
            "USER_DB_PATH": str(temp / "userdb/user_data.db"),
            "USER_DB_BACKUP_PATH": str(temp / "userdb/backup.db"),
            "USER_DB_BIND": "127.0.0.1",
        })
        procs["user-db"] = subprocess.Popen(
            [args.userdb_bin], cwd=temp / "userdb", env=udb_env,
            stdout=open_log(udb_log), stderr=subprocess.STDOUT,
        )
        wait_until(lambda: tcp_open("127.0.0.1", udb_port), 15, 0.1, "temp user-db port")
        now_ms = int(time.time() * 1000)
        conn = sqlite3.connect(temp / "userdb/user_data.db", timeout=5)
        conn.execute(
            "INSERT OR REPLACE INTO users (uuid7, username, created_at, updated_at) VALUES (?,?,?,?)",
            (USER_UUID, "E2EUser", now_ms, now_ms),
        )
        conn.commit()
        conn.close()

        # 2) Temp module dirs for engine discovery + local node launch.
        tts_manifest = Path(args.tts_module_dir) / "cockatiel_module_info.json"
        if not tts_manifest.is_file():
            raise RuntimeError(f"missing TTS manifest: {tts_manifest}")
        shutil.copy2(tts_manifest, temp / "modules/tts-rs/cockatiel_module_info.json")
        tts_bin = Path(args.tts_bin)
        if tts_bin.parent.name == "release" and tts_bin.parent.parent.name == "target":
            os.symlink(str(tts_bin.parent.parent), str(temp / "modules/tts-rs/target"))
        else:
            (temp / "modules/tts-rs/target/release").mkdir(parents=True, exist_ok=True)
            shutil.copy2(tts_bin, temp / "modules/tts-rs/target/release/cockatiel_tts_rs")
        shutil.copy2(
            repo / "modules/cockatiel_module-test_input-rs/cockatiel_module_info.json",
            temp / "modules/test-input/cockatiel_module_info.json",
        )
        ti_target = repo / "modules/cockatiel_module-test_input-rs/target"
        if ti_target.is_dir():
            os.symlink(str(ti_target), str(temp / "modules/test-input/target"))

        # 3) Engine config (from dev-config.json shape, all paths in temp).
        cfg = json.loads((repo / "cockatiel_engine-rs/dev-config.json").read_text())
        cfg.update({
            "port": engine_port,
            "node_port": node_port,
            "timeline_database_location": str(temp / "engine/timeline.db"),
            "timeline_database_backup_location": str(temp / "engine/backup.db"),
            "timeline_archive_location": str(temp / "engine/archive.db"),
            "stats_database_location": str(temp / "engine/stats.db"),
            "currency_rates_path": str(repo / "currency_rates.json"),
            "currency_rates_url": "http://127.0.0.1:1/",
            "currency_rates_refresh_secs": 3600,
            "module_placements": {} if primary else {"tts-rs": node_id},
            "node_advertise_ip": advertise_ip,
            "module_approval_policy": "auto-allow",
            "start_paused": False,
            "stream_live_check_secs": 3600 if primary else 1,
            "module_rescan_secs": 1,
            "recovery_grace_secs": 1,
            "timeline_backup_interval_secs": 3600,
            "timeline_integrity_check_on_open": False,
            "module_bans_enabled": False,
            "log_min_severity": 0.3,
            "inputs": [{"name": "test-input", "priority": 100}],
            "preprocessModules": [],
            "inprocessModules": [{"name": "tts-rs", "priority": 100}],
            "postprocessModules": [],
            "profiles": {
                "active": "auto",
                "adapters_profile_migrated": True,
                "initialized": True,
                "custom": {},
                "currently_live": {"abbr": "live", "color": "#dc2626", "modules": [] if primary else ["tts-rs"]},
                "not_live": {"abbr": "off", "color": "#1e3a8a", "modules": [] if primary else ["tts-rs"]},
            },
        })
        (temp / "config.json").write_text(json.dumps(cfg, indent=2))

        if not primary:
            # Reverse mode: the node dials the engine and is identified by the
            # shared COCKATIEL_NODE_TOKEN + pre-known node_id. The new node
            # registry requires inbound nodes to be approved (unknown nodes
            # become pending), so pre-approve this throwaway temp node.
            (temp / "nodes.json").write_text(json.dumps({
                "nodes": [{
                    "node_id": node_id,
                    "name": "e2e-node",
                    "approved": True,
                    "source": "outbound",
                }],
            }, indent=2))

        # TTS module_specific config read by the engine when it builds the
        # remote Start config_json. model is an absolute path on the node host.
        tts_data_config = {
            "module_specific": {
                "max_audio_bytes": 5242880,
                "max_chars": 1000,
                "model": tts_model,
                "play_locally": False,
                "reconnect_base_secs": 1,
                "reconnect_max_secs": 30,
                "v": 0,
                "volume": 1.0,
            }
        }
        (temp / "engine-data/modules/tts-rs/config.json").write_text(json.dumps(tts_data_config, indent=2))
        if primary:
            # The engine parent will register the remote module under the alias
            # `<system_name>-<source>`; its data-dir config lives under the alias.
            (temp / "engine-data/modules/e2e-primary-tts-rs").mkdir(parents=True, exist_ok=True)
            (temp / "engine-data/modules/e2e-primary-tts-rs/config.json").write_text(json.dumps(tts_data_config, indent=2))

        # Test-input config: rank 0.8, seeded user uuid, one injection.
        (temp / "testinput/config.json").write_text(json.dumps({
            "ip": connect_host,
            "port": engine_port,
            "module_name": "test-input",
            "position": 4,
            "priority": 100,
            "module_specific": {
                "username": "E2EUser",
                "message": "!tts hello",
                "platform": "twitch",
                "channel_id": "e2e-channel",
                "user_uuid7": USER_UUID,
                "rank": 0.8,
                "rank_name": "",
                "score": 0,
                "merits": 0,
                "demerits": 0,
                "name_color": "",
                "is_sponsor": False,
                "is_moderator": False,
                "is_admin": False,
                "is_owner": False,
                "post_connect_settle_ms": 500,
                "send_on_start": True,
                "interval_secs": 0,
                "watch_config": False,
            },
        }, indent=2))

        # 4) Start engine (cwd temp/engine -> ../config.json, tls/ under engine).
        eng_env = dict(base_env)
        procs["engine"] = subprocess.Popen(
            [args.engine_bin], cwd=temp / "engine", env=eng_env,
            stdout=open_log(engine_log), stderr=subprocess.STDOUT,
        )
        cert = temp / "engine/tls/cockatiel-cert.pem"
        wait_until(lambda: cert.is_file() and tcp_open(connect_host, engine_port), 30, 0.1, "engine TLS cert + module listener")
        if primary:
            wait_until(lambda: "Node link listening" in read_text(engine_log), 15, 0.1, "engine node link listener")
        else:
            wait_until(lambda: "Node link listening" in read_text(engine_log) or not remote, 15, 0.1, "engine node link listener")

        # 5) Start node. Primary mode: node only LISTENS (no engine IP/token/cert).
        #    Reverse mode: node dials the engine.
        if primary:
            if remote:
                remote_tmp = ssh_run(args.node_ssh, "mktemp -d /tmp/cockatiel-e2e-node.XXXXXX").strip()
                remote_node_pidfile = f"{remote_tmp}/node.pid"
                remote_data = f"{remote_tmp}/node-data"
                node_env = {
                    "COCKATIEL_NODE_LISTEN": f"0.0.0.0:{node_listen_port}",
                    "COCKATIEL_NODE_DATA_DIR": remote_data,
                    "COCKATIEL_MODULE_PATHS": node_module_paths,
                }
                if args.node_ld_library_path:
                    node_env["LD_LIBRARY_PATH"] = args.node_ld_library_path
                env_args = " ".join(f"{k}={shlex.quote(v)}" for k, v in node_env.items())
                remote_cmd = (
                    f"mkdir -p {shlex.quote(remote_data)} && "
                    f"echo $$ > {shlex.quote(remote_node_pidfile)} && "
                    f"exec env {env_args} {shlex.quote(node_bin_remote)}"
                )
                procs["node"] = subprocess.Popen(ssh_base + [args.node_ssh, remote_cmd], stdout=open_log(node_log), stderr=subprocess.STDOUT)
            else:
                node_env = dict(base_env)
                for k in ("COCKATIEL_NODE_TOKEN", "COCKATIEL_TLS_CERT", "COCKATIEL_ENGINE_IP", "COCKATIEL_ENGINE_PORT"):
                    node_env.pop(k, None)
                node_env.update({
                    "COCKATIEL_NODE_LISTEN": f"127.0.0.1:{node_listen_port}",
                    "COCKATIEL_NODE_DATA_DIR": str(temp / "node-data"),
                    "COCKATIEL_MODULE_PATHS": str(temp / "modules"),
                })
                procs["node"] = subprocess.Popen(
                    [args.node_bin], cwd=temp / "node-data", env=node_env,
                    stdout=open_log(node_log), stderr=subprocess.STDOUT,
                )
            wait_until(
                lambda: "inbound node listener started" in read_text(node_log),
                min(args.timeout, 30), 0.1, "node inbound listener",
            )

            # Engine control query (acts as the TUI): UI-initiated dial + auto-trust,
            # place tts-rs and start it immediately.
            pb = load_proto_pb2(repo, temp)
            control_client = EngineControlClient(
                pb, connect_host, engine_port, cert, 424242, timeout=min(args.timeout, 30),
            )
            control_client.handshake(min(args.timeout, 30))
            connect_payload = {
                "host": node_host,
                "port": node_listen_port,
                "name": "e2e-primary",
            }
            ok, result, err = control_client.query("node_connect", json.dumps(connect_payload), timeout=min(args.timeout, 60))
            if not ok:
                raise AssertionError(f"node_connect failed: {err}")
            if not isinstance(result, dict) or not result.get("accepted") or not result.get("online"):
                raise AssertionError(f"node_connect did not return accepted/online: {result!r}")
            node_connect_info = result
            node_id = str(result.get("node_id") or node_id)
            node_fingerprint = result.get("fingerprint") or ""
            remote_mods = result.get("modules") or []
            if not any((m.get("name") or m.get("module_name")) == "tts-rs" for m in remote_mods if isinstance(m, dict)):
                raise AssertionError(f"node_connect did not present discovered modules incl tts-rs: {result!r}")
            # New UX: connect only, then present inventory -> add selected as alias.
            add_payload = {
                "node_id": node_id,
                "system_name": "e2e-primary",
                "modules": ["tts-rs"],
                "start": True,
            }
            ok, add_res, err = control_client.query("node_add_modules", json.dumps(add_payload), timeout=min(args.timeout, 60))
            if not ok:
                raise AssertionError(f"node_add_modules failed: {err}")
            if not isinstance(add_res, dict):
                raise AssertionError(f"node_add_modules bad response: {add_res!r}")
            alias = "e2e-primary-tts-rs"
            if alias not in (add_res.get("added") or []):
                raise AssertionError(f"node_add_modules did not add alias {alias}: {add_res!r}")
            if alias not in (add_res.get("started") or []):
                raise AssertionError(f"node_add_modules did not start alias {alias} immediately: {add_res!r}")
            if add_res.get("warning"):
                raise AssertionError(f"node_add_modules returned warning: {add_res.get('warning')!r}")
            node_connect_info = dict(result, add=add_res, alias=alias)
            ok, nl, err = control_client.query("node_list", "{}", timeout=min(args.timeout, 30))
            if not ok:
                raise AssertionError(f"node_list failed: {err}")
            nodes = (nl or {}).get("nodes", []) if isinstance(nl, dict) else []
            match = next((n for n in nodes if n.get("node_id") == node_id), None)
            if not match or not match.get("online") or not match.get("approved"):
                raise AssertionError(f"node_list does not show node '{node_id}' online/approved: {nl!r}")
            if alias not in (match.get("placements") or []):
                raise AssertionError(f"node_list missing {alias} placement: {match!r}")
        else:
            node_env_common = {
                "COCKATIEL_ENGINE_IP": advertise_ip,
                "COCKATIEL_ENGINE_PORT": str(node_port),
                "COCKATIEL_NODE_TOKEN": node_token,
                "COCKATIEL_NODE_ID": node_id,
                "COCKATIEL_NODE_DATA_DIR": str(temp / "node-data"),
            }
            if remote:
                remote_tmp = ssh_run(args.node_ssh, "mktemp -d /tmp/cockatiel-e2e-node.XXXXXX").strip()
                remote_cert = f"{remote_tmp}/cockatiel-cert.pem"
                # Copy the engine cert to the node host (no scp dependency).
                cp = subprocess.run(ssh_base + [args.node_ssh, f"cat > {shlex.quote(remote_cert)}"], input=cert.read_bytes())
                if cp.returncode != 0:
                    raise RuntimeError("failed to copy engine cert to remote node")
                remote_node_pidfile = f"{remote_tmp}/node.pid"
                remote_data = f"{remote_tmp}/node-data"
                node_env = dict(node_env_common)
                node_env.update({
                    "COCKATIEL_TLS_CERT": remote_cert,
                    "COCKATIEL_NODE_DATA_DIR": remote_data,
                    "COCKATIEL_MODULE_PATHS": node_module_paths,
                })
                if args.node_ld_library_path:
                    node_env["LD_LIBRARY_PATH"] = args.node_ld_library_path
                env_args = " ".join(f"{k}={shlex.quote(v)}" for k, v in node_env.items())
                remote_cmd = (
                    f"mkdir -p {shlex.quote(remote_data)} && "
                    f"echo $$ > {shlex.quote(remote_node_pidfile)} && "
                    f"exec env {env_args} {shlex.quote(node_bin_remote)}"
                )
                procs["node"] = subprocess.Popen(ssh_base + [args.node_ssh, remote_cmd], stdout=open_log(node_log), stderr=subprocess.STDOUT)
            else:
                node_env = dict(base_env)
                node_env.update(node_env_common)
                node_env.update({
                    "COCKATIEL_TLS_CERT": str(cert),
                    "COCKATIEL_MODULE_PATHS": str(temp / "modules"),
                })
                procs["node"] = subprocess.Popen(
                    [args.node_bin], cwd=temp / "node-data", env=node_env,
                    stdout=open_log(node_log), stderr=subprocess.STDOUT,
                )

        # Node registers -> engine sends START op to node -> node launches TTS ->
        # TTS authenticates back to engine and registers !tts.
        wait_until(
            lambda: f"registered node '{node_id}'" in read_text(engine_log),
            min(args.timeout, 60), 0.2, "node registration with engine",
        )
        wait_until(
            lambda: "registered with engine" in read_text(node_log),
            min(args.timeout, 20), 0.1, "node log register/ack",
        )
        if primary and "accepted inbound TLS connection" not in read_text(node_log):
            raise AssertionError("node log does not show the inbound engine TLS connection")
        if primary and "source ui_dial" not in read_text(engine_log):
            raise AssertionError("engine log does not show a UI-dial (ui_dial) trusted node registration")
        wait_until(
            lambda: (
                "Reconnected: e2e-primary-tts-rs [" in read_text(engine_log)
                or "Approved: e2e-primary-tts-rs" in read_text(engine_log)
            ) and "e2e-primary-tts-rs registered" in read_text(engine_log),
            args.timeout, 0.3, "remote TTS alias connect + !tts command registration",
        )
        engine_text = read_text(engine_log)
        module_label = "e2e-primary-tts-rs" if primary else "tts-rs"
        start_logged = (
            f"starting {module_label} on {node_id}" in engine_text
            or f"restarting {module_label} on {node_id}" in engine_text
            or (
                "sent START op" in engine_text
                and f"for module '{module_label}' to node '{node_id}'" in engine_text
            )
        )
        if not start_logged:
            raise AssertionError("engine log does not show tts-rs being started on the node")
        if "node" not in read_text(node_log) and not remote:
            raise AssertionError("node log is empty; node did not start")

        if primary and control_client is not None:
            # A second UI node_connect to the same already-trusted node must
            # reconnect/auto-trust without a prompt.
            before_prompts = len(control_client.prompts)
            payload2 = dict(connect_payload)
            ok2, res2, err2 = control_client.query("node_connect", json.dumps(payload2), timeout=min(args.timeout, 60))
            if not ok2:
                raise AssertionError(f"second node_connect failed: {err2}")
            if not isinstance(res2, dict) or not res2.get("accepted") or not res2.get("online"):
                raise AssertionError(f"second node_connect did not return accepted/online: {res2!r}")
            if node_fingerprint and res2.get("fingerprint") != node_fingerprint:
                raise AssertionError(f"second node_connect fingerprint mismatch: {res2.get('fingerprint')!r} != {node_fingerprint!r}")
            if len(control_client.prompts) != before_prompts:
                raise AssertionError(f"second node_connect triggered a prompt: {control_client.prompts[before_prompts:]!r}")
            node_connect_second_info = res2
            wait_until(
                lambda: read_text(engine_log).count(f"registered node '{node_id}'") >= 2,
                10, 0.1, "second node registration (auto-trust)",
            )
            # The reconnect fences the old node session and restarts placed
            # modules; wait for the fresh TTS instance to register its command
            # before injecting chat.
            wait_until(
                lambda: read_text(engine_log).count("e2e-primary-tts-rs registered") >= 2,
                min(args.timeout, 60), 0.2, "restarted remote TTS alias command registration",
            )
            time.sleep(1.5)  # allow the runtime pipeline-config sync to apply the alias stage

        # 6) Start test-input locally with a minted JWT (secret path accepted by
        #    the engine without PIN approval; local fixture only).
        ti_jwt = mint_jwt(jwt_secret, TEST_INPUT_UUID, "test-input")
        ti_env = dict(base_env)
        ti_env.update({"COCKATIEL_SECRET": ti_jwt, "COCKATIEL_TLS_CERT": str(cert)})
        ti_env.pop("COCKATIEL_PIN", None)
        ti_env.pop("COCKATIEL_JWT_SECRET", None)
        # test-input connects to the module-facing address/port (127.0.0.1 is
        # fine when the engine is local even in remote-node mode).
        procs["test-input"] = subprocess.Popen(
            [args.test_input_bin], cwd=temp / "testinput", env=ti_env,
            stdout=open_log(ti_log), stderr=subprocess.STDOUT,
        )
        wait_until(
            lambda: "injected '!tts hello'" in read_text(ti_log),
            min(args.timeout, 30), 0.1, "test-input injection",
        )
        # Proof TTS actually received and rendered the command on the node.
        wait_until(
            lambda: "rendering speech for" in read_text(node_log),
            args.timeout, 0.2, "remote TTS rendering speech",
        )

        # 7) Poll a file snapshot of the locked timeline DB until the terminal
        #    row with audio is persisted.
        snap_dir = temp / "snap"

        def complete_row():
            try:
                rows = snapshot_rows(temp / "engine/timeline.db", snap_dir)
            except sqlite3.Error:
                return None
            if not rows:
                return None
            for r in rows:
                (_uuid_hex, raw, processed, status, flags, err, blob_len, blob) = r
                if status == "complete" and blob_len and blob_len > 0 and blob:
                    return r
            return None

        row = wait_until(complete_row, args.timeout, 0.25, "persisted timeline row with audio")
        (_uuid_hex, raw, processed, status, flags, err, blob_len, blob) = row

        # Node-side evidence that TTS ran remotely (config materialized + clip).
        if remote:
            evidence = ssh_run(
                args.node_ssh,
                f"test -f {shlex.quote(remote_data)}/modules/e2e-primary-tts-rs/config.json && echo ok || echo missing",
            ).strip()
            if evidence != "ok":
                raise AssertionError(f"remote node did not materialize tts-rs config ({evidence})")
        else:
            node_cfg = temp / "node-data/modules/e2e-primary-tts-rs/config.json"
            if not node_cfg.is_file():
                raise AssertionError(f"node did not materialize config at {node_cfg}")
            materialized = json.loads(node_cfg.read_text())
            if materialized.get("module_specific", {}).get("model") != tts_model:
                raise AssertionError("node-materialized TTS config missing expected model path")

        # 8) Stop test-input + engine cleanly, then query the real (unlocked) DB
        #    + decode the WAV. Node/TTS are torn down in finally.
        terminate(procs.get("test-input"), "test-input")
        procs["test-input"] = None
        terminate(procs.get("engine"), "engine")
        procs["engine"] = None

        conn = sqlite3.connect(temp / "engine/timeline.db", timeout=5)
        rows = conn.execute(
            "SELECT hex(uuid7), raw_message, processed_message, pipeline_status, flags, "
            "error_message, length(data_blob), data_blob FROM timeline_events "
            "WHERE raw_message LIKE '%!tts hello%' ORDER BY persisted_at DESC"
        ).fetchall()
        conn.close()
        if not rows:
            raise AssertionError("no timeline row for !tts hello in final DB")

        good = None
        for r in rows:
            (_uuid_hex, raw, processed, status, flags, err, blob_len, blob) = r
            if status == "complete" and blob_len and blob_len > 0 and blob:
                good = r
                break
        if good is None:
            raise AssertionError(f"no complete !tts hello row with audio; rows={[(r[1], r[3], r[4], r[6], r[5]) for r in rows]}")
        (uuid_hex, raw, processed, status, flags, err, blob_len, blob) = good
        flags = flags or ""
        if raw != "!tts hello":
            raise AssertionError(f"raw_message mismatch: {raw!r}")
        if "!tts hello" not in (processed or ""):
            raise AssertionError(f"processed_message missing command: {processed!r}")
        if "audio_type=audio/wav" not in flags:
            raise AssertionError(f"missing audio/wav flag: {flags!r}")
        if err:
            raise AssertionError(f"row has error_message: {err!r}")
        wav = parse_wav_header(blob)
        if blob_len != len(blob):
            raise AssertionError("blob length mismatch in DB read")

        elapsed = time.time() - started
        raw_uuid = bytes.fromhex(uuid_hex)
        try:
            uuid7 = raw_uuid.decode("utf-8")
            if not all(32 <= ord(c) < 127 for c in uuid7):
                raise ValueError
        except (UnicodeDecodeError, ValueError):
            uuid7 = "0x" + raw_uuid.hex()
        listener_line = next(
            (ln.strip() for ln in read_text(engine_log).splitlines() if "Node link listening" in ln),
            "",
        )
        if primary:
            mode_desc = "primary listen (engine dials node)" + (
                f" remote ssh ({args.node_ssh})" if remote else " local node (temp)"
            )
        else:
            mode_desc = f"reverse/outbound {'remote ssh (' + args.node_ssh + ')' if remote else 'local node (temp)'}"
        lines = [
            "E2E REMOTE TTS: PASS",
            f"  mode: {mode_desc}",
            f"  node_id: {node_id}",
        ]
        if primary:
            lines.append(f"  engine node listener: {listener_line}")
            nc = node_connect_info or {}
            lines.append(
                "  node_connect: accepted={} online={} placements={} started={} fingerprint={}".format(
                    nc.get("accepted"), nc.get("online"), nc.get("placements"),
                    nc.get("started"), nc.get("fingerprint"),
                )
            )
            if node_connect_second_info is not None:
                nc2 = node_connect_second_info
                lines.append(
                    "  second node_connect: accepted={} online={} fingerprint_match={}".format(
                        nc2.get("accepted"), nc2.get("online"),
                        nc2.get("fingerprint") == node_fingerprint,
                    )
                )
        lines += [
            f"  row uuid7: {uuid7}",
            f"  raw_message: {raw!r}",
            f"  processed_message: {processed!r}",
            f"  pipeline_status: {status}",
            f"  flags: {flags!r}",
            f"  audio bytes: {len(blob)} (audio/wav, RIFF/WAVE)",
            "  wav: {channels} ch, {bits}-bit, {sample_rate} Hz, {frames} frames, {duration_secs:.3f}s".format(
                bits=wav["sample_width_bytes"] * 8, **wav
            ),
            f"  runtime: {elapsed:.1f}s",
        ]
        print("\n".join(lines), flush=True)
        return 0
    except Exception as e:
        failure = e
        eprint(f"E2E REMOTE TTS: FAIL: {e}")
        for name, path in (("engine", engine_log), ("node", node_log), ("testinput", ti_log), ("userdb", udb_log)):
            text = read_text(path)
            if text:
                eprint(f"--- {name} log (tail) ---")
                eprint("\n".join(text.splitlines()[-40:]))
        eprint(f"temp dir: {temp}")
        return 1
    finally:
        if control_client is not None:
            try:
                control_client.close()
            except Exception:
                pass
        if remote:
            cleanup_remote_node()
        for key in ("test-input", "node", "engine", "user-db"):
            terminate(procs.get(key), key)
        for f in log_files.values():
            try:
                f.close()
            except Exception:
                pass
        if args.keep_temp:
            print(f"kept temp dir: {temp}", flush=True)
        else:
            shutil.rmtree(temp, ignore_errors=True)
        if not args.skip_live_check:
            problems = []
            for port, before in live_before.items():
                if not before:
                    continue
                after = listener_pids(port)
                if not after:
                    problems.append(f"port {port} listener disappeared (was {sorted(before)})")
                for pid in before:
                    if not pid_alive(pid):
                        problems.append(f"live pid {pid} on port {port} exited")
            if problems:
                eprint("LIVE STACK CHECK FAILED: " + "; ".join(problems))
                if failure is None:
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os._exit(1)
            elif any(live_before.values()):
                print(
                    "live stack: unchanged ("
                    + ", ".join(f"{port}->{sorted(live_before[port])}" for port in sorted(live_before) if live_before[port])
                    + ")",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
