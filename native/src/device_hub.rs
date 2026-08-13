//! Multi-speaker device hub: concurrent XiaoAI client sessions with routed RPC/stream.

use open_xiaoai::base::VERSION;
use open_xiaoai::services::audio::config::AudioConfig;
use open_xiaoai::services::connect::data::{AppMessage, Request, Response, Stream};
use pyo3::types::{PyBytes, PyString};
use pyo3::Python;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::Duration;
use tokio::sync::{mpsc, oneshot, Mutex, RwLock};
use tokio_tungstenite::tungstenite::Message;
use uuid::Uuid;

use crate::python::PythonManager;

/// Outbound write commands for a single device session (serialized writer).
enum WriteCmd {
    Text(String),
    Binary(Vec<u8>),
    Close,
}

#[derive(Clone, Debug)]
pub struct DeviceInfo {
    pub id: String,
    pub sn: String,
    pub model: String,
    pub peer: String,
}

struct DeviceEntry {
    info: DeviceInfo,
    write_tx: mpsc::Sender<WriteCmd>,
    pending: Arc<Mutex<HashMap<String, oneshot::Sender<Response>>>>,
    player_ready: Arc<AtomicBool>,
}

pub struct DeviceHub {
    devices: RwLock<HashMap<String, Arc<DeviceEntry>>>,
    /// Preferred playback / RPC target when caller omits device_id.
    default_id: RwLock<Option<String>>,
    /// Temporary override for current TTS pipeline (phone target).
    playback_override: RwLock<Option<String>>,
    /// device_id associated with the active playback token.
    playback_token_device: RwLock<Option<(u64, String)>>,
}

static HUB: LazyLock<DeviceHub> = LazyLock::new(DeviceHub::new);

impl DeviceHub {
    fn new() -> Self {
        Self {
            devices: RwLock::new(HashMap::new()),
            default_id: RwLock::new(None),
            playback_override: RwLock::new(None),
            playback_token_device: RwLock::new(None),
        }
    }

    pub fn instance() -> &'static Self {
        &HUB
    }

    pub async fn list_devices(&self) -> Vec<DeviceInfo> {
        let devices = self.devices.read().await;
        let mut list: Vec<DeviceInfo> = devices.values().map(|e| e.info.clone()).collect();
        list.sort_by(|a, b| a.id.cmp(&b.id));
        list
    }

    pub async fn get_default_id(&self) -> Option<String> {
        self.default_id.read().await.clone()
    }

    pub async fn set_default_id(&self, id: Option<String>) -> bool {
        if let Some(ref device_id) = id {
            if !self.devices.read().await.contains_key(device_id) {
                return false;
            }
        }
        *self.default_id.write().await = id;
        true
    }

    pub async fn set_playback_override(&self, id: Option<String>) {
        *self.playback_override.write().await = id;
    }

    pub async fn get_playback_override(&self) -> Option<String> {
        self.playback_override.read().await.clone()
    }

    pub async fn bind_playback_token(&self, token: u64, device_id: String) {
        *self.playback_token_device.write().await = Some((token, device_id));
    }

    pub async fn device_for_playback_token(&self, token: Option<u64>) -> Option<String> {
        let guard = self.playback_token_device.read().await;
        match (token, guard.as_ref()) {
            (Some(t), Some((tok, id))) if *tok == t => Some(id.clone()),
            (None, Some((_, id))) => Some(id.clone()),
            _ => None,
        }
    }

    pub async fn clear_playback_token(&self, token: Option<u64>) {
        let mut guard = self.playback_token_device.write().await;
        match (token, guard.as_ref()) {
            (Some(t), Some((tok, _))) if *tok == t => *guard = None,
            (None, Some(_)) => *guard = None,
            _ => {}
        }
    }

    /// Resolve which device to use for playback/RPC.
    pub async fn resolve_device_id(&self, explicit: Option<&str>) -> Option<String> {
        if let Some(id) = explicit {
            if !id.is_empty() && self.devices.read().await.contains_key(id) {
                return Some(id.to_string());
            }
            // explicit but offline
            if !id.is_empty() {
                return None;
            }
        }
        if let Some(id) = self.playback_override.read().await.clone() {
            if self.devices.read().await.contains_key(&id) {
                return Some(id);
            }
        }
        if let Some(id) = self.default_id.read().await.clone() {
            if self.devices.read().await.contains_key(&id) {
                return Some(id);
            }
        }
        // Fallback: single online device, or first sorted id.
        let devices = self.devices.read().await;
        if devices.is_empty() {
            return None;
        }
        if devices.len() == 1 {
            return devices.keys().next().cloned();
        }
        let mut ids: Vec<_> = devices.keys().cloned().collect();
        ids.sort();
        ids.into_iter().next()
    }

    async fn get_entry(&self, device_id: &str) -> Option<Arc<DeviceEntry>> {
        self.devices.read().await.get(device_id).cloned()
    }

    pub async fn send_stream(
        &self,
        device_id: &str,
        tag: &str,
        bytes: Vec<u8>,
    ) -> Result<(), String> {
        let entry = self
            .get_entry(device_id)
            .await
            .ok_or_else(|| format!("device not connected: {device_id}"))?;
        let stream = Stream::new(tag, bytes, None);
        let bin = serde_json::to_vec(&stream).map_err(|e| e.to_string())?;
        entry
            .write_tx
            .send(WriteCmd::Binary(bin))
            .await
            .map_err(|_| format!("device write channel closed: {device_id}"))
    }

    pub async fn call_remote(
        &self,
        device_id: &str,
        command: &str,
        payload: Option<Value>,
        timeout_millis: Option<u64>,
    ) -> Result<Response, String> {
        let entry = self
            .get_entry(device_id)
            .await
            .ok_or_else(|| format!("device not connected: {device_id}"))?;

        let uid = Uuid::new_v4().to_string();
        let (tx, rx) = oneshot::channel();
        {
            let mut pending = entry.pending.lock().await;
            pending.insert(uid.clone(), tx);
        }

        let request = Request {
            id: uid.clone(),
            command: command.to_string(),
            payload,
        };
        let text =
            serde_json::to_string(&AppMessage::Request(request)).map_err(|e| e.to_string())?;
        if entry.write_tx.send(WriteCmd::Text(text)).await.is_err() {
            let mut pending = entry.pending.lock().await;
            pending.remove(&uid);
            return Err(format!("device write channel closed: {device_id}"));
        }

        let timeout = Duration::from_millis(timeout_millis.unwrap_or(10_000));
        match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(resp)) => Ok(resp),
            Ok(Err(_)) => {
                entry.pending.lock().await.remove(&uid);
                Err("response channel closed".into())
            }
            Err(_) => {
                entry.pending.lock().await.remove(&uid);
                Err("request timeout".into())
            }
        }
    }

    pub async fn ensure_player_ready(&self, device_id: &str) {
        let Some(entry) = self.get_entry(device_id).await else {
            return;
        };
        if entry.player_ready.swap(true, Ordering::SeqCst) {
            return;
        }
        let _ = self
            .call_remote(
                device_id,
                "start_play",
                Some(json!(playback_config())),
                None,
            )
            .await;
    }

    pub async fn mark_player_not_ready(&self, device_id: &str) {
        if let Some(entry) = self.get_entry(device_id).await {
            entry.player_ready.store(false, Ordering::SeqCst);
        }
    }

    pub async fn stop_play(&self, device_id: &str) {
        self.mark_player_not_ready(device_id).await;
        let _ = self.call_remote(device_id, "stop_play", None, None).await;
    }

    async fn register(&self, entry: Arc<DeviceEntry>) {
        let id = entry.info.id.clone();
        let peer = entry.info.peer.clone();
        let mut devices = self.devices.write().await;
        if let Some(old) = devices.insert(id.clone(), entry) {
            let _ = old.write_tx.try_send(WriteCmd::Close);
        }
        let mut default = self.default_id.write().await;
        if default.is_none() {
            *default = Some(id.clone());
        }
        crate::pylog!("[DeviceHub] registered device id={} peer={}", id, peer);
    }

    async fn unregister_by_channel(&self, write_tx: &mpsc::Sender<WriteCmd>) {
        let id_removed = {
            let mut devices = self.devices.write().await;
            let key = devices.iter().find_map(|(k, e)| {
                if e.write_tx.same_channel(write_tx) {
                    Some(k.clone())
                } else {
                    None
                }
            });
            if let Some(k) = key {
                devices.remove(&k);
                Some(k)
            } else {
                None
            }
        };

        if let Some(id) = id_removed {
            let mut default = self.default_id.write().await;
            if default.as_deref() == Some(id.as_str()) {
                let devices = self.devices.read().await;
                *default = {
                    let mut ids: Vec<_> = devices.keys().cloned().collect();
                    ids.sort();
                    ids.into_iter().next()
                };
            }
            crate::pylog!("[DeviceHub] unregistered device id={}", id);
        }
    }

    /// Run one accepted WebSocket client session until disconnect.
    pub async fn run_session<S>(&self, ws_stream: S, peer: String, audio_input_enabled: bool)
    where
        S: futures_util::Stream<Item = Result<Message, tokio_tungstenite::tungstenite::Error>>
            + futures_util::Sink<Message, Error = tokio_tungstenite::tungstenite::Error>
            + Unpin
            + Send
            + 'static,
    {
        use futures_util::{SinkExt, StreamExt};

        let (mut sink, mut stream) = ws_stream.split();
        let (write_tx, mut write_rx) = mpsc::channel::<WriteCmd>(64);
        let pending: Arc<Mutex<HashMap<String, oneshot::Sender<Response>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let player_ready = Arc::new(AtomicBool::new(false));

        // Provisional id = peer until SN is known.
        let provisional_id = format!("peer:{}", peer.replace(':', "_"));
        let entry = Arc::new(DeviceEntry {
            info: DeviceInfo {
                id: provisional_id.clone(),
                sn: String::new(),
                model: String::new(),
                peer: peer.clone(),
            },
            write_tx: write_tx.clone(),
            pending: pending.clone(),
            player_ready: player_ready.clone(),
        });
        self.register(entry).await;
        let boot_id = provisional_id.clone();

        // Writer task
        let writer = tokio::spawn(async move {
            while let Some(cmd) = write_rx.recv().await {
                match cmd {
                    WriteCmd::Text(t) => {
                        if sink.send(Message::Text(t.into())).await.is_err() {
                            break;
                        }
                    }
                    WriteCmd::Binary(b) => {
                        if sink.send(Message::Binary(b.into())).await.is_err() {
                            break;
                        }
                    }
                    WriteCmd::Close => {
                        let _ = sink.close().await;
                        break;
                    }
                }
            }
        });

        // Post-connect bootstrap: announce + optional record + identify SN.
        let hub = Self::instance();
        let boot_tx = write_tx.clone();
        let boot_pending = pending.clone();
        let boot_player = player_ready.clone();
        let boot_peer = peer.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(1)).await;

            let _ = hub
                .call_remote(
                    &boot_id,
                    "run_shell",
                    Some(json!("/usr/sbin/tts_play.sh '已连接'".to_string())),
                    Some(15_000),
                )
                .await;

            if audio_input_enabled {
                // Start recording only when this session is the default device.
                let devices = hub.devices.read().await;
                let my_ids: Vec<String> = devices
                    .iter()
                    .filter(|(_, e)| e.write_tx.same_channel(&boot_tx))
                    .map(|(id, _)| id.clone())
                    .collect();
                let default_now = hub.default_id.read().await.clone();
                drop(devices);
                let should_record = match default_now {
                    Some(d) => my_ids.iter().any(|id| id == &d),
                    None => my_ids.len() == 1,
                };
                if should_record {
                    if let Some(id) = my_ids.first() {
                        let _ = hub
                            .call_remote(
                                id,
                                "start_recording",
                                Some(json!(AudioConfig {
                                    pcm: "noop".into(),
                                    channels: 1,
                                    bits_per_sample: 16,
                                    sample_rate: 16000,
                                    period_size: 1440 / 4,
                                    buffer_size: 1440,
                                })),
                                None,
                            )
                            .await;
                    }
                }
            }

            // Identify device SN/model and re-key registry.
            // Resolve current id for this channel (may still be provisional).
            let current = {
                let devices = hub.devices.read().await;
                devices
                    .iter()
                    .find_map(|(id, e)| {
                        if e.write_tx.same_channel(&boot_tx) {
                            Some(id.clone())
                        } else {
                            None
                        }
                    })
                    .unwrap_or(boot_id.clone())
            };

            if let Ok(resp) = hub
                .call_remote(
                    &current,
                    "run_shell",
                    Some(json!("echo $(micocfg_model) $(micocfg_sn)".to_string())),
                    Some(5_000),
                )
                .await
            {
                if let Some(data) = resp.data {
                    let stdout = data
                        .get("stdout")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    let line = if stdout.is_empty() {
                        data.as_str().unwrap_or("").trim().to_string()
                    } else {
                        stdout
                    };
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    let model = parts.first().copied().unwrap_or("unknown").to_string();
                    let sn = parts.get(1).copied().unwrap_or("").to_string();
                    if !sn.is_empty() && sn != "unknown" {
                        let new_id = sn.clone();
                        let new_entry = Arc::new(DeviceEntry {
                            info: DeviceInfo {
                                id: new_id.clone(),
                                sn: sn.clone(),
                                model: model.clone(),
                                peer: boot_peer.clone(),
                            },
                            write_tx: boot_tx.clone(),
                            pending: boot_pending.clone(),
                            player_ready: boot_player.clone(),
                        });
                        {
                            let mut devices = hub.devices.write().await;
                            // Remove any id that uses this channel.
                            let stale: Vec<String> = devices
                                .iter()
                                .filter(|(_, e)| e.write_tx.same_channel(&boot_tx))
                                .map(|(k, _)| k.clone())
                                .collect();
                            for k in stale {
                                devices.remove(&k);
                            }
                            devices.insert(new_id.clone(), new_entry);
                        }
                        {
                            let mut default = hub.default_id.write().await;
                            if default.as_deref() == Some(current.as_str())
                                || default.as_deref() == Some(boot_id.as_str())
                                || default.is_none()
                            {
                                *default = Some(new_id.clone());
                            }
                        }
                        crate::pylog!(
                            "[DeviceHub] device identified id={} model={} peer={}",
                            new_id,
                            model,
                            boot_peer
                        );
                    }
                }
            }
        });

        // Read loop
        while let Some(msg) = stream.next().await {
            match msg {
                Ok(Message::Text(text)) => {
                    if let Ok(app_msg) = serde_json::from_str::<AppMessage>(&text) {
                        match app_msg {
                            AppMessage::Response(response) => {
                                let mut pending_map = pending.lock().await;
                                if let Some(tx) = pending_map.remove(&response.id) {
                                    let _ = tx.send(response);
                                }
                            }
                            AppMessage::Request(request) => {
                                let id = request.id.clone();
                                let response = match request.command.as_str() {
                                    "get_version" => Response {
                                        id: id.clone(),
                                        code: Some(0),
                                        msg: Some("success".into()),
                                        data: Some(json!(VERSION.to_string())),
                                    },
                                    _ => Response::from_error(&id, "command not found"),
                                };
                                if let Ok(data) =
                                    serde_json::to_string(&AppMessage::Response(response))
                                {
                                    let _ = write_tx.send(WriteCmd::Text(data)).await;
                                }
                            }
                            AppMessage::Event(event) => {
                                if let Ok(event_json) = serde_json::to_string(&event) {
                                    let data = Python::with_gil(|py| {
                                        PyString::new(py, &event_json).into()
                                    });
                                    let _ =
                                        PythonManager::instance().call_fn("on_event", Some(data));
                                }
                            }
                            AppMessage::Stream(_) => {}
                        }
                    }
                }
                Ok(Message::Binary(bytes)) => {
                    if let Ok(stream_msg) = serde_json::from_slice::<Stream>(&bytes) {
                        if stream_msg.tag == "record" {
                            let default = self.get_default_id().await;
                            let devices = self.devices.read().await;
                            let owner_id = devices.iter().find_map(|(id, e)| {
                                if e.write_tx.same_channel(&write_tx) {
                                    Some(id.clone())
                                } else {
                                    None
                                }
                            });
                            drop(devices);
                            let allow = match (&default, &owner_id) {
                                (Some(d), Some(o)) => d == o,
                                _ => true,
                            };
                            if allow {
                                let data = Python::with_gil(|py| {
                                    PyBytes::new(py, &stream_msg.bytes).into()
                                });
                                let _ = PythonManager::instance()
                                    .call_fn("on_input_data", Some(data));
                            }
                        }
                    }
                }
                Ok(Message::Close(_)) | Err(_) => break,
                _ => {}
            }
        }

        let _ = write_tx.send(WriteCmd::Close).await;
        let _ = writer.await;
        self.unregister_by_channel(&write_tx).await;
    }
}

fn playback_config() -> AudioConfig {
    AudioConfig {
        pcm: "noop".into(),
        channels: 1,
        bits_per_sample: 16,
        sample_rate: 24000,
        period_size: 1200,
        buffer_size: 4800,
    }
}
