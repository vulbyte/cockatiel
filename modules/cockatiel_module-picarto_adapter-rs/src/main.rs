//! picarto-adapter — Picarto.tv chat ingest, send, and delete.
//!
//! Connects to the Picarto bot WebSocket as `wss://chat.picarto.tv/bot/
//! username=<bot>&password=<oauth-token>` and bridges chat frames to the
//! Cockatiel engine on the `MessagePreProcess` path. Engine `SendToPlatforms`
//! payloads are sent back over the same socket, including a post-send
//! `removeMessage` when the engine asks for a trigger message to be deleted.
//!
//! Scope is intentionally small: ingest, send, delete. No moderation,
//! whisper, or richer Picarto events yet.

use futures_util::{SinkExt, StreamExt};
use prost::Message;
use serde_json::{json, Value};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, Mutex as AsyncMutex};
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::protocol::Message as WsMessage;
use tracing::{error, info, warn};
use tracing_subscriber::FmtSubscriber;

use cockatiel_client::proto::container_for_engine::Payload as EnginePayload;
use cockatiel_client::proto::container_for_module::Payload as ModulePayload;
use cockatiel_client::proto::*;
use cockatiel_client::CockatielClient;

type WsWriteHalf = futures_util::stream::SplitSink<
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>,
    WsMessage,
>;

type PicartoWs =
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>;

const PLATFORM: &str = "picarto";
const DEFAULT_RECONNECT_BASE_SECS: u32 = 1;
const DEFAULT_RECONNECT_MAX_SECS: u32 = 30;
const DEFAULT_OUTBOUND_QUEUE_CAP: u32 = 64;
const ENV_USERNAME: &str = "PICARTO_USERNAME";
const ENV_OAUTH_TOKEN: &str = "PICARTO_OAUTH_TOKEN";
const ENV_KEYS: &[&str] = &[ENV_USERNAME, ENV_OAUTH_TOKEN];
const INSTANCE_LOCK: &str = ".picarto-adapter.lock";

/// Mirrors the Twitch adapter: create `.env` with every expected key present
/// (empty when unset) and owner-only permissions, so the engine/TUI credential
/// form has one stable place to write secrets.
fn ensure_env_file() {
    let path = std::path::Path::new(".env");
    let mut root = std::collections::BTreeMap::<String, String>::new();
    if let Ok(content) = std::fs::read_to_string(path) {
        for line in content.lines() {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            if let Some((k, v)) = line.split_once('=') {
                root.insert(k.trim().to_string(), v.trim().to_string());
            }
        }
    }
    for key in ENV_KEYS {
        root.entry((*key).to_string())
            .or_default();
    }
    let body = root
        .into_iter()
        .map(|(k, v)| format!("{k}={v}"))
        .collect::<Vec<_>>()
        .join("\n")
        + "\n";
    // Write the complete file ourselves so the mode is 0600 and existing
    // values survive.
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        if let Ok(mut f) = std::fs::OpenOptions::new()
            .create(true)
            .truncate(true)
            .write(true)
            .mode(0o600)
            .open(path)
        {
            let _ = f.write_all(body.as_bytes());
        }
    }
    #[cfg(not(unix))]
    {
        let _ = std::fs::write(path, body);
    }
}

/// Acquire an exclusive, OS-level lock in the module's config dir so two
/// Picarto adapters cannot race the same engine session. The lock is held for
/// the process lifetime and released on exit/crash.
fn acquire_single_instance_lock() -> std::io::Result<std::fs::File> {
    let file = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(INSTANCE_LOCK)?;
    file.try_lock()?;
    Ok(file)
}

// ── config ─────────────────────────────────────────────────────────────────

#[derive(Debug, Clone, PartialEq)]
struct Settings {
    username: String,
    oauth_token: String,
    reconnect_base_secs: u32,
    reconnect_max_secs: u32,
    outbound_queue_cap: u32,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            username: String::new(),
            oauth_token: String::new(),
            reconnect_base_secs: DEFAULT_RECONNECT_BASE_SECS,
            reconnect_max_secs: DEFAULT_RECONNECT_MAX_SECS,
            outbound_queue_cap: DEFAULT_OUTBOUND_QUEUE_CAP,
        }
    }
}

impl Settings {
    /// Parse `config.json` and apply env fallbacks for credentials. Values in
    /// `module_specific` win when non-empty; otherwise the env var is used.
    fn from_json_str(raw: &str, env: impl Fn(&str) -> Option<String>) -> Self {
        let root: Value = serde_json::from_str(raw).unwrap_or(Value::Null);
        let ms = root.get("module_specific").unwrap_or(&Value::Null);
        let cfg_string = |key: &str| {
            ms.get(key)
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        };
        let fallback = |cfg: String, env_key: &str| {
            if cfg.trim().is_empty() {
                env(env_key).unwrap_or_default()
            } else {
                cfg
            }
        };
        Self {
            username: fallback(cfg_string("username"), ENV_USERNAME),
            oauth_token: fallback(cfg_string("oauth_token"), ENV_OAUTH_TOKEN),
            reconnect_base_secs: u32_field(ms, "reconnect_base_secs", DEFAULT_RECONNECT_BASE_SECS),
            reconnect_max_secs: u32_field(ms, "reconnect_max_secs", DEFAULT_RECONNECT_MAX_SECS),
            outbound_queue_cap: u32_field(ms, "outbound_queue_cap", DEFAULT_OUTBOUND_QUEUE_CAP),
        }
    }

    /// Load settings from a config file path. A missing/unreadable/invalid file
    /// behaves like an empty config, leaving credentials to the env fallbacks
    /// and the remaining knobs at their defaults.
    fn from_config_file(path: &Path, env: impl Fn(&str) -> Option<String>) -> Self {
        let raw = std::fs::read_to_string(path).unwrap_or_default();
        Self::from_json_str(&raw, env)
    }
}

/// Write the tuning knobs into `config.json` with their defaults when missing.
/// These are not credentials and must never be part of the TUI credential form.
fn backfill_config_defaults() {
    backfill_config_defaults_at(Path::new("config.json"));
}

fn backfill_config_defaults_at(path: &Path) {
    let Ok(raw) = std::fs::read_to_string(path) else { return };
    let Ok(mut root) = serde_json::from_str::<Value>(&raw) else { return };
    let Some(obj) = root.as_object_mut() else { return };
    let ms = obj
        .entry("module_specific".to_string())
        .or_insert_with(|| json!({}));
    let Some(ms) = ms.as_object_mut() else { return };
    let before = ms.clone();
    ms.entry("reconnect_base_secs".to_string())
        .or_insert_with(|| json!(DEFAULT_RECONNECT_BASE_SECS));
    ms.entry("reconnect_max_secs".to_string())
        .or_insert_with(|| json!(DEFAULT_RECONNECT_MAX_SECS));
    ms.entry("outbound_queue_cap".to_string())
        .or_insert_with(|| json!(DEFAULT_OUTBOUND_QUEUE_CAP));
    if *ms != before {
        if let Ok(pretty) = serde_json::to_string_pretty(&root) {
            let _ = std::fs::write(path, pretty);
        }
    }
}

fn u32_field(ms: &Value, key: &str, default: u32) -> u32 {
    let parsed = ms.get(key).and_then(|v| {
        v.as_u64()
            .or_else(|| v.as_str().and_then(|s| s.trim().parse::<u64>().ok()))
    });
    parsed
        .map(|v| v.min(u32::MAX as u64) as u32)
        .unwrap_or(default)
}

// ── pure protocol helpers ──────────────────────────────────────────────────

/// A single Picarto chat message, decoded from the fields of an `m` object.
#[derive(Debug, Clone, PartialEq, Eq)]
struct PicartoMessage {
    channel_id: String,
    channel_name: String,
    channel_color: String,
    /// Epoch milliseconds. Deliberately 64-bit: timestamps have no 32-bit
    /// alternative that survives past 2038.
    timestamp_ms: i64,
    id: String,
    text: String,
    user_id: String,
    username: String,
    user_color: String,
    avatar: String,
    /// The original message object, serialized. Carries id/colour/avatar through
    /// to `ChatMessage.raw_data` for downstream modules.
    raw_data: Vec<u8>,
}

impl PicartoMessage {
    /// Map a Picarto message onto the engine's `ChatMessage`. The user id falls
    /// back to the username and the channel id to the channel name when Picarto
    /// omits either.
    fn to_chat_message(&self) -> ChatMessage {
        // Picarto's `u` is the stable account id used to anchor the user-db
        // record; `n` is the human display name. The engine creates the local
        // user from `user_data.username` when it first sees the id, so passing
        // `n` there (and `u` as user_uuid7) gets both halves right.
        let username = if self.username.trim().is_empty() {
            self.user_id.clone()
        } else {
            self.username.clone()
        };
        let user_data = if username.is_empty() {
            None
        } else {
            Some(UserData {
                username,
                ..Default::default()
            })
        };
        ChatMessage {
            platform: PLATFORM.to_string(),
            raw_data: self.raw_data.clone(),
            raw_message: self.text.clone(),
            user_uuid7: if self.user_id.trim().is_empty() {
                self.username.clone()
            } else {
                self.user_id.clone()
            },
            command: None,
            user_data,
            channel_id: if self.channel_id.trim().is_empty() {
                self.channel_name.clone()
            } else {
                self.channel_id.clone()
            },
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AuthResult {
    Success,
    Failure,
}

/// `wss://chat.picarto.tv/bot/username=<bot>&password=<oauth-token>`.
fn build_picarto_url(username: &str, token: &str) -> String {
    format!("wss://chat.picarto.tv/bot/username={username}&password={token}")
}

/// Recognize an authentication frame. Returns `None` for any other frame type.
fn parse_auth_frame(value: &Value) -> Option<AuthResult> {
    if value.get("t").and_then(Value::as_str) != Some("authentication") {
        return None;
    }
    if value
        .get("success")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        Some(AuthResult::Success)
    } else {
        Some(AuthResult::Failure)
    }
}

fn value_to_string(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Bool(b)) => b.to_string(),
        _ => String::new(),
    }
}

fn parse_picarto_message(value: &Value) -> Option<PicartoMessage> {
    let obj = value.as_object()?;
    Some(PicartoMessage {
        channel_id: value_to_string(obj.get("c")),
        channel_name: value_to_string(obj.get("rn")),
        channel_color: value_to_string(obj.get("rc")),
        timestamp_ms: obj
            .get("a")
            .and_then(|v| v.as_i64().or_else(|| v.as_u64().map(|n| n as i64)))
            .unwrap_or(0),
        id: value_to_string(obj.get("id")),
        text: value_to_string(obj.get("m")),
        user_id: value_to_string(obj.get("u")),
        username: value_to_string(obj.get("n")),
        user_color: value_to_string(obj.get("k")),
        avatar: value_to_string(obj.get("i")),
        raw_data: serde_json::to_vec(value).unwrap_or_default(),
    })
}

/// Extract chat messages from a `{"t":"c","m": ...}` frame. Picarto sometimes
/// sends `m` as a single object instead of an array.
fn extract_chat_messages(frame: &Value) -> Vec<PicartoMessage> {
    match frame.get("m") {
        Some(Value::Array(items)) => items.iter().filter_map(parse_picarto_message).collect(),
        Some(Value::Object(_)) => parse_picarto_message(frame.get("m").unwrap())
            .into_iter()
            .collect(),
        _ => Vec::new(),
    }
}

/// `{"type":"chat","message":"..."}`.
fn chat_send_frame(text: &str) -> Value {
    json!({ "type": "chat", "message": text })
}

/// `{"type":"removeMessage","messageId":"...","channelId":"..."}`.
fn delete_frame(message_id: &str, channel_id: &str) -> Value {
    json!({
        "type": "removeMessage",
        "messageId": message_id,
        "channelId": channel_id,
    })
}

// ── engine plumbing ────────────────────────────────────────────────────────

#[derive(Clone, Default)]
struct EngineIdentity {
    auth: String,
    instance: String,
    module: String,
}

async fn send_container(
    write: &Arc<AsyncMutex<WsWriteHalf>>,
    identity: &Arc<AsyncMutex<EngineIdentity>>,
    payload: EnginePayload,
) {
    let id = identity.lock().await.clone();
    let container = ContainerForEngine {
        version: 3,
        auth_token: id.auth,
        module_name: id.module,
        module_instance_uuid7: id.instance,
        payload: Some(payload),
    };
    let mut buf = Vec::new();
    if container.encode(&mut buf).is_err() {
        error!("Failed to encode engine container");
        return;
    }
    if let Err(e) = write.lock().await.send(WsMessage::Binary(buf)).await {
        error!("Failed to send container to engine: {e}");
    }
}

async fn forward_chat_to_engine(
    write: &Arc<AsyncMutex<WsWriteHalf>>,
    identity: &Arc<AsyncMutex<EngineIdentity>>,
    message: PicartoMessage,
) {
    let pre = MessagePreProcess {
        message_uuid7: String::new(),
        raw_message: Some(message.to_chat_message()),
        audio: vec![],
        audio_type: String::new(),
    };
    send_container(write, identity, EnginePayload::MessagePreProcess(pre)).await;
}

/// Reconnect sleep for the engine socket, clamped to the configured maximum.
fn next_backoff(current: u32, max: u32) -> u32 {
    current.saturating_mul(2).min(max.max(1))
}

// ── Picarto session ────────────────────────────────────────────────────────

async fn handle_outbound(ws: &mut PicartoWs, send: &SendToPlatforms) -> Result<(), String> {
    if !send.msg.is_empty() {
        let frame = chat_send_frame(&send.msg);
        ws.send(WsMessage::Text(frame.to_string()))
            .await
            .map_err(|e| format!("picarto chat send failed: {e}"))?;
        info!("[Picarto Outbound] sent chat message");
    }

    if !send.delete_message_id.is_empty() {
        // Picarto's chat send targets the bot's own channel, but removeMessage
        // needs the source channel id — which the engine passes through here.
        let frame = delete_frame(&send.delete_message_id, &send.channel_id);
        ws.send(WsMessage::Text(frame.to_string()))
            .await
            .map_err(|e| format!("picarto delete failed: {e}"))?;
        info!(
            "[Picarto Outbound] removed message {} in channel {}",
            send.delete_message_id, send.channel_id
        );
    }
    Ok(())
}

/// One Picarto WebSocket session: connect, authenticate, then select between
/// inbound chat frames and outbound engine sends. Any socket failure returns an
/// error so the caller applies exponential backoff.
async fn run_picarto_session(
    settings: &Settings,
    write: &Arc<AsyncMutex<WsWriteHalf>>,
    identity: &Arc<AsyncMutex<EngineIdentity>>,
    outbound: &mut mpsc::Receiver<SendToPlatforms>,
) -> Result<(), String> {
    let url = build_picarto_url(&settings.username, &settings.oauth_token);
    let mut request = url
        .into_client_request()
        .map_err(|e| format!("invalid Picarto request: {e}"))?;
    let user_agent = format!("PTV-BOT-{}", settings.username);
    request.headers_mut().insert(
        "User-Agent",
        user_agent
            .parse()
            .map_err(|e| format!("invalid Picarto User-Agent: {e}"))?,
    );

    let (mut ws, _) = connect_async(request)
        .await
        .map_err(|e| format!("Picarto connect failed: {e}"))?;
    info!("Connected to Picarto chat WebSocket");

    // Wait for the authentication frame before reading chat or sending.
    loop {
        match ws.next().await {
            Some(Ok(WsMessage::Text(text))) => {
                let value: Value = match serde_json::from_str(&text) {
                    Ok(v) => v,
                    Err(e) => {
                        warn!("Unparseable Picarto auth frame: {text} ({e})");
                        continue;
                    }
                };
                match parse_auth_frame(&value) {
                    Some(AuthResult::Success) => {
                        info!("Authenticated with Picarto chat");
                        break;
                    }
                    Some(AuthResult::Failure) => {
                        return Err(format!(
                            "Picarto authentication failed for username '{}' — the OAuth token does not match that account. Use the channel account that generated the token (a separate bot account cannot join another channel), and regenerate it at https://oauth.picarto.tv/chat/bot",
                            settings.username
                        ));
                    }
                    None => {}
                }
            }
            Some(Ok(WsMessage::Ping(payload))) => {
                let _ = ws.send(WsMessage::Pong(payload)).await;
            }
            Some(Ok(WsMessage::Close(frame))) => {
                return Err(format!("Picarto closed before auth: {frame:?}"));
            }
            Some(Ok(_)) => {}
            Some(Err(e)) => return Err(format!("Picarto WebSocket error: {e}")),
            None => return Err("Picarto socket ended before auth".to_string()),
        }
    }

    loop {
        tokio::select! {
            msg = ws.next() => {
                match msg {
                    Some(Ok(WsMessage::Text(text))) => {
                        let value: Value = match serde_json::from_str(&text) {
                            Ok(v) => v,
                            Err(e) => {
                                warn!("Unparseable Picarto frame: {text} ({e})");
                                continue;
                            }
                        };
                        if value.get("t").and_then(Value::as_str) == Some("c") {
                            for message in extract_chat_messages(&value) {
                                info!("[Picarto Chat] {}: {}", message.username, message.text);
                                forward_chat_to_engine(write, identity, message).await;
                            }
                        }
                    }
                    Some(Ok(WsMessage::Ping(payload))) => {
                        let _ = ws.send(WsMessage::Pong(payload)).await;
                    }
                    Some(Ok(WsMessage::Close(frame))) => {
                        return Err(format!("Picarto connection closed: {frame:?}"));
                    }
                    Some(Err(e)) => return Err(format!("Picarto WebSocket error: {e}")),
                    None => return Err("Picarto connection ended".to_string()),
                    _ => {}
                }
            }
            send = outbound.recv() => {
                match send {
                    Some(send) => {
                        if let Err(e) = handle_outbound(&mut ws, &send).await {
                            error!("{e}");
                            return Err(e);
                        }
                    }
                    None => return Ok(()),
                }
            }
        }
    }
}

async fn run_picarto_task(
    settings: Settings,
    write: Arc<AsyncMutex<WsWriteHalf>>,
    identity: Arc<AsyncMutex<EngineIdentity>>,
    mut outbound: mpsc::Receiver<SendToPlatforms>,
) {
    let base = settings.reconnect_base_secs.max(1);
    let max = settings.reconnect_max_secs.max(base);
    let mut backoff = base;

    loop {
        match run_picarto_session(&settings, &write, &identity, &mut outbound).await {
            Ok(()) => {
                info!("Picarto outbound channel closed — stopping platform task");
                return;
            }
            Err(e) => {
                // A rejected token will keep being rejected. Do not hammer the
                // auth endpoint on the normal 1→30s ladder: retry every five
                // minutes so an operator can fix the credential in the TUI
                // without a connect/disconnect log storm (and without risking
                // a chat lockout).
                if e.contains("authentication failed") {
                    backoff = backoff.max(300);
                }
                warn!("Picarto session ended: {e} — reconnecting in {backoff}s");
            }
        }
        tokio::time::sleep(Duration::from_secs(backoff as u64)).await;
        backoff = (backoff.saturating_mul(2)).min(max).max(if backoff >= 300 { 300 } else { 0 });
    }
}

// ── main ───────────────────────────────────────────────────────────────────

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let subscriber = FmtSubscriber::builder()
        .with_max_level(tracing::Level::INFO)
        .with_ansi(false)
        .with_writer(std::io::stderr)
        .finish();
    tracing::subscriber::set_global_default(subscriber).unwrap();

    // Single-instance guard, mirrored from the Twitch adapter: two adapters
    // racing the same nick get one evicted by the engine (which surfaces as a
    // TLS/connection drop). Hold an OS lock for the process lifetime.
    let _instance_lock: Option<std::fs::File> = match acquire_single_instance_lock() {
        Ok(f) => Some(f),
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
            error!(
                "Another picarto-adapter instance is already running for this config dir — exiting (the engine would evict one anyway)."
            );
            return Ok(());
        }
        Err(e) => {
            warn!("Could not acquire the single-instance lock ({e}); continuing without it");
            None
        }
    };

    // Credentials may have been written by the engine/TUI into `.env` (the
    // sibling adapters use the same client helper). This must happen before
    // settings are read, or a token stored only in `.env` looks missing and the
    // adapter exits — which the supervisor sees as a crash loop.
    ensure_env_file();
    cockatiel_client::load_env_file(".env");
    backfill_config_defaults();
    let settings =
        Settings::from_config_file(Path::new("config.json"), |key| std::env::var(key).ok());
    if settings.username.trim().is_empty() || settings.oauth_token.trim().is_empty() {
        error!(
            "Picarto credentials missing: set module_specific.username/oauth_token in config.json \
             or {ENV_USERNAME}/{ENV_OAUTH_TOKEN}. Generate a bot token at \
             https://oauth.picarto.tv/chat/bot"
        );
        std::process::exit(1);
    }

    let client = CockatielClient::connect("config.json").await?;
    let (write, mut read) = client.stream.split();
    let write_shared: Arc<AsyncMutex<WsWriteHalf>> = Arc::new(AsyncMutex::new(write));
    let identity: Arc<AsyncMutex<EngineIdentity>> = Arc::new(AsyncMutex::new(EngineIdentity {
        auth: client.auth_token.clone(),
        instance: client.instance_uuid7.clone(),
        module: client.config.module_name.clone(),
    }));
    info!(
        "picarto-adapter connected as '{}'",
        client.config.module_name
    );

    let queue_cap = settings.outbound_queue_cap.max(1) as usize;
    let (outbound_tx, outbound_rx) = mpsc::channel::<SendToPlatforms>(queue_cap);

    let write_for_engine = Arc::clone(&write_shared);
    let identity_for_engine = Arc::clone(&identity);
    let engine_base = settings.reconnect_base_secs.max(1);
    let engine_max = settings.reconnect_max_secs.max(engine_base);

    // Engine read loop + session supervisor. Reconnects with backoff and swaps
    // in the fresh write half + identity so the Picarto task never holds stale
    // credentials.
    tokio::spawn(async move {
        loop {
            loop {
                let Some(msg) = read.next().await else { break };
                let data = match msg {
                    Ok(WsMessage::Binary(data)) => data,
                    Ok(WsMessage::Close(_)) => {
                        info!("Engine closed connection");
                        break;
                    }
                    Ok(_) => continue,
                    Err(e) => {
                        warn!("Engine WebSocket error: {e}");
                        break;
                    }
                };
                let Ok(container) = ContainerForModule::decode(data.as_ref()) else {
                    continue;
                };
                match container.payload {
                    Some(ModulePayload::AuthVerify(_)) => {
                        let id = identity_for_engine.lock().await.clone();
                        let reply = EnginePayload::AuthVerify(AuthVerify { cur_auth: id.auth });
                        send_container(&write_for_engine, &identity_for_engine, reply).await;
                    }
                    Some(ModulePayload::SendToPlatforms(send)) => {
                        match outbound_tx.try_send(send) {
                            Ok(()) => {}
                            Err(mpsc::error::TrySendError::Full(_)) => {
                                warn!("Picarto outbound queue full — dropping platform send");
                            }
                            Err(mpsc::error::TrySendError::Closed(_)) => {
                                error!("Picarto outbound queue closed — platform send dropped");
                            }
                        }
                    }
                    Some(ModulePayload::Shutdown(_)) => {
                        info!("Engine requested shutdown — exiting");
                        std::process::exit(0);
                    }
                    // Adapters only produce MessagePreProcess; never echo a
                    // stage ack for platform-originated messages.
                    _ => {}
                }
            }

            info!("Engine disconnected — reconnecting...");
            let mut backoff = engine_base;
            loop {
                tokio::time::sleep(Duration::from_secs(backoff as u64)).await;
                match CockatielClient::connect("config.json").await {
                    Ok(conn) => {
                        info!("Reconnected to engine");
                        let (w, r) = conn.stream.split();
                        *write_for_engine.lock().await = w;
                        *identity_for_engine.lock().await = EngineIdentity {
                            auth: conn.auth_token,
                            instance: conn.instance_uuid7,
                            module: conn.config.module_name,
                        };
                        read = r;
                        break;
                    }
                    Err(e) => {
                        warn!("Engine reconnect failed: {e} — retrying in {backoff}s");
                        backoff = next_backoff(backoff, engine_max);
                    }
                }
            }
        }
    });

    tokio::spawn(run_picarto_task(
        settings,
        Arc::clone(&write_shared),
        Arc::clone(&identity),
        outbound_rx,
    ));

    loop {
        tokio::time::sleep(Duration::from_secs(3600)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn frame_message() -> Value {
        json!({
            "t": "c",
            "m": [{
                "c": "chan-1",
                "rn": "Channel One",
                "rc": "#123456",
                "a": 1_700_000_000_123i64,
                "id": "msg-1",
                "m": "hello world",
                "u": "user-9",
                "n": "alice",
                "k": "#abcdef",
                "i": "https://example.test/avatar.png"
            }]
        })
    }

    #[test]
    fn builds_the_verified_wss_url() {
        assert_eq!(
            build_picarto_url("mybot", "oauth-token"),
            "wss://chat.picarto.tv/bot/username=mybot&password=oauth-token"
        );
    }

    #[test]
    fn parses_auth_success_failure_and_other_frames() {
        assert_eq!(
            parse_auth_frame(&json!({"t": "authentication", "success": true})),
            Some(AuthResult::Success)
        );
        assert_eq!(
            parse_auth_frame(&json!({"t": "authentication", "success": false})),
            Some(AuthResult::Failure)
        );
        assert_eq!(
            parse_auth_frame(&json!({"t": "authentication"})),
            Some(AuthResult::Failure)
        );
        assert_eq!(parse_auth_frame(&json!({"t": "c", "m": []})), None);
    }

    #[test]
    fn extracts_all_message_fields_from_an_array() {
        let messages = extract_chat_messages(&frame_message());
        assert_eq!(messages.len(), 1);
        let m = &messages[0];
        assert_eq!(m.channel_id, "chan-1");
        assert_eq!(m.channel_name, "Channel One");
        assert_eq!(m.channel_color, "#123456");
        assert_eq!(m.timestamp_ms, 1_700_000_000_123);
        assert_eq!(m.id, "msg-1");
        assert_eq!(m.text, "hello world");
        assert_eq!(m.user_id, "user-9");
        assert_eq!(m.username, "alice");
        assert_eq!(m.user_color, "#abcdef");
        assert_eq!(m.avatar, "https://example.test/avatar.png");

        let raw: Value = serde_json::from_slice(&m.raw_data).unwrap();
        assert_eq!(raw["id"], "msg-1");
        assert_eq!(raw["k"], "#abcdef");
    }

    #[test]
    fn extracts_a_single_object_m() {
        let mut frame = frame_message();
        frame["m"] = frame["m"][0].clone();
        let messages = extract_chat_messages(&frame);
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0].id, "msg-1");
        assert_eq!(messages[0].text, "hello world");
    }

    #[test]
    fn extraction_handles_missing_and_bad_m() {
        assert!(extract_chat_messages(&json!({"t": "c"})).is_empty());
        assert!(extract_chat_messages(&json!({"t": "c", "m": []})).is_empty());
        assert!(extract_chat_messages(&json!({"t": "c", "m": "nope"})).is_empty());
        assert!(extract_chat_messages(&json!({"t": "c", "m": [1, 2]})).is_empty());
    }

    #[test]
    fn builds_chat_send_and_delete_frames() {
        assert_eq!(
            chat_send_frame("hi there"),
            json!({"type": "chat", "message": "hi there"})
        );
        assert_eq!(
            delete_frame("msg-1", "chan-1"),
            json!({
                "type": "removeMessage",
                "messageId": "msg-1",
                "channelId": "chan-1"
            })
        );
    }

    #[test]
    fn maps_picarto_message_to_chat_message() {
        let m = extract_chat_messages(&frame_message()).remove(0);
        let chat = m.to_chat_message();
        assert_eq!(chat.platform, "picarto");
        assert_eq!(chat.raw_message, "hello world");
        assert_eq!(chat.user_uuid7, "user-9", "the account id is the anchor");
        assert_eq!(chat.channel_id, "chan-1");
        assert!(chat.command.is_none());
        assert_eq!(
            chat.user_data.as_ref().map(|u| u.username.as_str()),
            Some("alice"),
            "the display name comes from `n`, not the account id"
        );
        let raw: Value = serde_json::from_slice(&chat.raw_data).unwrap();
        assert_eq!(raw["id"], "msg-1");
        assert_eq!(raw["i"], "https://example.test/avatar.png");
    }

    #[test]
    fn mapping_falls_back_to_username_and_channel_name() {
        let raw = json!({
            "c": "",
            "rn": "fallback-channel",
            "a": 5,
            "id": "m1",
            "m": "text",
            "u": "",
            "n": "bob"
        });
        let m = parse_picarto_message(&raw).unwrap();
        let chat = m.to_chat_message();
        assert_eq!(chat.user_uuid7, "bob");
        assert_eq!(
            chat.user_data.as_ref().map(|u| u.username.as_str()),
            Some("bob")
        );
        assert_eq!(chat.channel_id, "fallback-channel");
    }

    fn temp_config(contents: &str) -> PathBuf {
        use std::sync::atomic::{AtomicU64, Ordering};
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let unique = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "cockatiel-picarto-{}-{unique}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.json");
        std::fs::write(&path, contents).unwrap();
        path
    }

    #[test]
    fn backfill_writes_tuning_defaults_without_touching_credentials() {
        let path = temp_config(
            r#"{"module_specific":{"username":"bot","oauth_token":"tok"}}"#,
        );
        backfill_config_defaults_at(&path);
        let root: Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        let ms = &root["module_specific"];
        assert_eq!(ms["username"], "bot");
        assert_eq!(ms["oauth_token"], "tok");
        assert_eq!(ms["reconnect_base_secs"], DEFAULT_RECONNECT_BASE_SECS);
        assert_eq!(ms["reconnect_max_secs"], DEFAULT_RECONNECT_MAX_SECS);
        assert_eq!(ms["outbound_queue_cap"], DEFAULT_OUTBOUND_QUEUE_CAP);
    }

    #[test]
    fn config_reads_module_specific_values() {
        let path = temp_config(
            r#"{
                "module_specific": {
                    "username": "botname",
                    "oauth_token": "tok",
                    "reconnect_base_secs": 2,
                    "reconnect_max_secs": 60,
                    "outbound_queue_cap": 8
                }
            }"#,
        );
        let settings = Settings::from_config_file(&path, |_| None);
        assert_eq!(
            settings,
            Settings {
                username: "botname".into(),
                oauth_token: "tok".into(),
                reconnect_base_secs: 2,
                reconnect_max_secs: 60,
                outbound_queue_cap: 8,
            }
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn config_accepts_the_tui_written_string_numbers() {
        // Credential forms write every value as a string; the tuning knobs must
        // still parse, not silently fall back to defaults.
        let path = temp_config(
            r#"{
                "module_specific": {
                    "reconnect_base_secs": "3",
                    "reconnect_max_secs": "45",
                    "outbound_queue_cap": "16"
                }
            }"#,
        );
        let settings = Settings::from_config_file(&path, |_| None);
        assert_eq!(settings.reconnect_base_secs, 3);
        assert_eq!(settings.reconnect_max_secs, 45);
        assert_eq!(settings.outbound_queue_cap, 16);
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn config_uses_env_fallbacks_and_defaults() {
        let path = temp_config(r#"{"module_specific": {}}"#);
        let settings = Settings::from_config_file(&path, |key| match key {
            ENV_USERNAME => Some("envbot".into()),
            ENV_OAUTH_TOKEN => Some("envtok".into()),
            _ => None,
        });
        assert_eq!(
            settings,
            Settings {
                username: "envbot".into(),
                oauth_token: "envtok".into(),
                reconnect_base_secs: DEFAULT_RECONNECT_BASE_SECS,
                reconnect_max_secs: DEFAULT_RECONNECT_MAX_SECS,
                outbound_queue_cap: DEFAULT_OUTBOUND_QUEUE_CAP,
            }
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn config_prefers_non_empty_config_over_env() {
        let path =
            temp_config(r#"{"module_specific": {"username": "cfg", "oauth_token": "cfgtok"}}"#);
        let settings = Settings::from_config_file(&path, |_| Some("env".into()));
        assert_eq!(settings.username, "cfg");
        assert_eq!(settings.oauth_token, "cfgtok");
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn missing_config_yields_empty_credentials_and_defaults() {
        let missing = std::env::temp_dir().join("cockatiel-picarto-does-not-exist.json");
        let settings = Settings::from_config_file(&missing, |_| None);
        assert!(settings.username.is_empty());
        assert!(settings.oauth_token.is_empty());
        assert_eq!(settings.reconnect_base_secs, DEFAULT_RECONNECT_BASE_SECS);
        assert_eq!(settings.reconnect_max_secs, DEFAULT_RECONNECT_MAX_SECS);
        assert_eq!(settings.outbound_queue_cap, DEFAULT_OUTBOUND_QUEUE_CAP);
    }

    #[test]
    fn backoff_doubles_and_clamps() {
        assert_eq!(next_backoff(1, 30), 2);
        assert_eq!(next_backoff(16, 30), 30);
        assert_eq!(next_backoff(30, 30), 30);
        assert_eq!(next_backoff(u32::MAX, 30), 30);
    }
}
