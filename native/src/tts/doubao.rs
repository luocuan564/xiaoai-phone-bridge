use reqwest::Client;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::io::AsyncBufReadExt;
use tokio::sync::mpsc;
use tokio::sync::oneshot;
use tokio_stream::StreamExt;

const DEFAULT_URL: &str = "https://openspeech.bytedance.com/api/v3/tts/unidirectional";
const REQUEST_TIMEOUT: Duration = Duration::from_secs(60);

/// Doubao TTS client
pub struct DoubaoStreamClient {
    app_id: String,
    access_key: String,
    resource_id: String,
    speaker: String,
    api_url: String,
}

impl DoubaoStreamClient {
    pub fn new(app_id: String, access_key: String, resource_id: String, speaker: String) -> Self {
        Self {
            app_id,
            access_key,
            resource_id,
            speaker,
            api_url: DEFAULT_URL.to_string(),
        }
    }

    fn build_payload(
        &self,
        text: &str,
        format: &str,
        sample_rate: u32,
        speed: f32,
        context_texts: Option<Vec<String>>,
        emotion: Option<String>,
    ) -> Value {
        // context_texts 必须放在 additions 内（官方文档 req_params.additions.context_texts）
        // 与 nekomomo-tts doubao_ws_client 对齐
        let mut additions = json!({
            "explicit_language": "zh-cn",
            "disable_markdown_filter": true,
        });

        let is_icl_2 = self.resource_id == "seed-icl-2.0"
            || self.resource_id.starts_with("seed-icl-2");
        let is_tts_2 = self.resource_id == "seed-tts-2.0"
            || self.resource_id.starts_with("seed-tts-2")
            || is_icl_2;

        let has_context = context_texts
            .as_ref()
            .map(|c| !c.is_empty())
            .unwrap_or(false);

        if is_tts_2 {
            if let Some(ref ctx) = context_texts {
                if !ctx.is_empty() {
                    additions["context_texts"] = json!(ctx);
                }
            }
        }

        let mut audio_params = json!({
            "format": format,
            "sample_rate": sample_rate,
            "enable_timestamp": false,
            "speech_rate": speed,
            "speed": speed,
        });

        if let Some(ref emo) = emotion {
            audio_params["emotion"] = json!(emo);
        }

        let mut req_params = json!({
            "text": text,
            "speaker": self.speaker,
            "audio_params": audio_params,
            "additions": additions.to_string(),
        });

        // 官方 2.0 音色：可同时挂顶层 context_texts
        if self.resource_id == "seed-tts-2.0" {
            if let Some(ref ctx) = context_texts {
                if !ctx.is_empty() {
                    req_params["context_texts"] = json!(ctx);
                }
            }
        }

        // 声音复刻 2.0：
        // - 不传 model 时默认 standard，会过滤 context_texts / 指令能力 → 听感发平
        // - 情感指令必须用 seed-tts-2.0-expressive（文档：仅 ICL2.0 的 model 枚举）
        if is_icl_2 {
            req_params["model"] = if has_context {
                json!("seed-tts-2.0-expressive")
            } else {
                // 无情感指令时用 standard，首包更稳
                json!("seed-tts-2.0-standard")
            };
        }

        // 仅 1.0 音色指定 seed-tts-1.1
        if self.resource_id == "seed-tts-1.0" {
            req_params["model"] = json!("seed-tts-1.1");
        }

        json!({
            "user": { "uid": "xiaoai-phone-bridge" },
            "req_params": req_params,
        })
    }

    /// Parse one JSON line from the API response.
    /// Returns Some(audio_bytes) for data, None for final marker.
    fn parse_line(line: &str) -> Result<Option<Vec<u8>>, String> {
        let data: Value =
            serde_json::from_str(line).map_err(|e| format!("JSON parse error: {}", e))?;

        let code = data.get("code").and_then(|v| v.as_i64()).unwrap_or(0);

        if code == 0 {
            if let Some(b64_data) = data.get("data").and_then(|v| v.as_str()) {
                if !b64_data.is_empty() {
                    let audio_bytes = base64::Engine::decode(
                        &base64::engine::general_purpose::STANDARD,
                        b64_data,
                    )
                    .map_err(|e| format!("Base64 decode error: {}", e))?;
                    return Ok(Some(audio_bytes));
                }
            }
            Ok(Some(Vec::new()))
        } else if code == 20000000 {
            Ok(None)
        } else {
            let msg = data
                .get("message")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            Err(format!("API error code {}: {}", code, msg))
        }
    }

    /// Stream audio chunks via channel (for streaming playback).
    pub async fn stream_audio(
        &self,
        text: &str,
        format: &str,
        sample_rate: u32,
        speed: f32,
        context_texts: Option<Vec<String>>,
        emotion: Option<String>,
        tx: mpsc::Sender<Vec<u8>>,
    ) -> Result<(), String> {
        self.stream_audio_with_ready(
            text,
            format,
            sample_rate,
            speed,
            context_texts,
            emotion,
            tx,
            None,
        )
        .await
    }

    /// Stream audio chunks via channel and notify when the request is accepted.
    pub async fn stream_audio_with_ready(
        &self,
        text: &str,
        format: &str,
        sample_rate: u32,
        speed: f32,
        context_texts: Option<Vec<String>>,
        emotion: Option<String>,
        tx: mpsc::Sender<Vec<u8>>,
        ready_tx: Option<oneshot::Sender<Result<(), String>>>,
    ) -> Result<(), String> {
        let payload = self.build_payload(
            text,
            format,
            sample_rate,
            speed,
            context_texts.clone(),
            emotion.clone(),
        );
        let model_log = payload
            .pointer("/req_params/model")
            .and_then(|v| v.as_str())
            .unwrap_or("-");
        let additions_log = payload
            .pointer("/req_params/additions")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        crate::pylog!(
            "[TTS] Sending stream request to Doubao: format={}, resource_id={}, speaker={}, model={}, text_len={}, additions={}",
            format,
            self.resource_id,
            self.speaker,
            model_log,
            text.chars().count(),
            additions_log
        );

        let client = Client::builder()
            .timeout(REQUEST_TIMEOUT)
            .build()
            .map_err(|e| format!("Client build error: {}", e))?;

        let response = client
            .post(&self.api_url)
            .header("X-Api-App-Id", &self.app_id)
            .header("X-Api-Access-Key", &self.access_key)
            .header("X-Api-Resource-Id", &self.resource_id)
            .header("Content-Type", "application/json")
            .header("Connection", "keep-alive")
            .json(&payload)
            .send()
            .await
            .map_err(|e| format!("HTTP request failed: {}", e))?;

        if !response.status().is_success() {
            let status = response.status();
            let body = response.text().await.unwrap_or_default();
            if let Some(ready_tx) = ready_tx {
                let _ = ready_tx.send(Err(format!("API returned status {}: {}", status, body)));
            }
            return Err(format!("API returned status {}: {}", status, body));
        }

        let byte_stream = response.bytes_stream();
        let stream_reader = tokio_util::io::StreamReader::new(
            byte_stream.map(|r| r.map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))),
        );
        let mut lines = tokio::io::BufReader::new(stream_reader).lines();
        let mut ready_tx = ready_tx;

        while let Some(line) = lines
            .next_line()
            .await
            .map_err(|e| format!("Read line error: {}", e))?
        {
            if line.is_empty() {
                continue;
            }
            let parsed_line = match Self::parse_line(&line) {
                Ok(parsed_line) => parsed_line,
                Err(err) => {
                    if let Some(tx_ready) = ready_tx.take() {
                        let _ = tx_ready.send(Err(err.clone()));
                    }
                    return Err(err);
                }
            };

            match parsed_line {
                Some(bytes) if !bytes.is_empty() => {
                    if let Some(tx_ready) = ready_tx.take() {
                        let _ = tx_ready.send(Ok(()));
                    }
                    if tx.send(bytes).await.is_err() {
                        return Ok(());
                    }
                }
                Some(_) => {
                    if let Some(tx_ready) = ready_tx.take() {
                        let _ = tx_ready.send(Ok(()));
                    }
                    continue;
                }
                None => {
                    if let Some(tx_ready) = ready_tx.take() {
                        let _ = tx_ready.send(Ok(()));
                    }
                    break;
                }
            }
        }

        if let Some(tx_ready) = ready_tx.take() {
            let _ = tx_ready.send(Err("TTS synthesis returned empty stream".to_string()));
        }

        Ok(())
    }

    /// Fetch all audio data at once (for non-streaming playback).
    pub async fn fetch_audio(
        &self,
        text: &str,
        format: &str,
        sample_rate: u32,
        speed: f32,
        context_texts: Option<Vec<String>>,
        emotion: Option<String>,
    ) -> Result<Vec<u8>, String> {
        crate::pylog!(
            "[TTS] Sending non-stream request to Doubao: format={}, resource_id={}, speaker={}, text_len={}",
            format,
            self.resource_id,
            self.speaker,
            text.chars().count()
        );

        let client = Client::builder()
            .timeout(REQUEST_TIMEOUT)
            .build()
            .map_err(|e| format!("Client build error: {}", e))?;

        let payload = self.build_payload(text, format, sample_rate, speed, context_texts, emotion);

        let response = client
            .post(&self.api_url)
            .header("X-Api-App-Id", &self.app_id)
            .header("X-Api-Access-Key", &self.access_key)
            .header("X-Api-Resource-Id", &self.resource_id)
            .header("Content-Type", "application/json")
            .header("Connection", "keep-alive")
            .json(&payload)
            .send()
            .await
            .map_err(|e| format!("HTTP request failed: {}", e))?;

        if !response.status().is_success() {
            let status = response.status();
            let body = response.text().await.unwrap_or_default();
            return Err(format!("API returned status {}: {}", status, body));
        }

        let byte_stream = response.bytes_stream();
        let stream_reader = tokio_util::io::StreamReader::new(
            byte_stream.map(|r| r.map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))),
        );
        let mut lines = tokio::io::BufReader::new(stream_reader).lines();
        let mut all_data = Vec::new();

        while let Some(line) = lines
            .next_line()
            .await
            .map_err(|e| format!("Read line error: {}", e))?
        {
            if line.is_empty() {
                continue;
            }
            match Self::parse_line(&line)? {
                Some(bytes) if !bytes.is_empty() => {
                    all_data.extend_from_slice(&bytes);
                }
                Some(_) => continue,
                None => break,
            }
        }

        if all_data.is_empty() {
            return Err("TTS synthesis returned empty audio".to_string());
        }

        Ok(all_data)
    }
}
