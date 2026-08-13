use crate::device_hub::DeviceHub;
use open_xiaoai::base::AppError;
use open_xiaoai::services::connect::message::WsStream;
use std::env;
use tokio::net::{TcpListener, TcpStream};
use tokio_tungstenite::{accept_async, accept_hdr_async};

pub struct AppServer;

/// Check if audio input is enabled via environment variable.
/// Supports: "true"/"false", "1"/"0", "yes"/"no", etc.
/// Defaults to true if not set or invalid.
fn is_audio_input_enabled() -> bool {
    match env::var("AUDIO_INPUT_ENABLE") {
        Ok(val) => {
            let val = val.trim().to_lowercase();
            matches!(val.as_str(), "true" | "1" | "yes" | "on")
        }
        Err(_) => true,
    }
}

impl AppServer {
    pub async fn connect(stream: TcpStream) -> Result<WsStream, AppError> {
        let expected_token = std::env::var("OPEN_XIAOAI_TOKEN").unwrap_or_default();
        if !expected_token.is_empty() {
            use tokio_tungstenite::tungstenite::handshake::server::{
                ErrorResponse, Request, Response,
            };
            let ws_stream =
                accept_hdr_async(stream, move |req: &Request, response: Response| {
                    let auth = req
                        .headers()
                        .get("Authorization")
                        .and_then(|v| v.to_str().ok())
                        .unwrap_or("");
                    if auth != format!("Bearer {}", expected_token) {
                        let error: ErrorResponse =
                            tokio_tungstenite::tungstenite::http::Response::builder()
                                .status(401)
                                .body(Some("Unauthorized".to_string()))
                                .unwrap();
                        return Err(error);
                    }
                    Ok(response)
                })
                .await?;
            Ok(WsStream::Server(ws_stream))
        } else {
            let ws_stream = accept_async(stream).await?;
            Ok(WsStream::Server(ws_stream))
        }
    }

    pub async fn run() {
        let addr = "0.0.0.0:4399";
        let listener = TcpListener::bind(&addr)
            .await
            .expect(format!("[AppServer] ❌ 绑定地址失败: {}", &addr).as_str());
        crate::pylog!("[AppServer] ✅ 已启动(多设备): {:?}", addr);
        loop {
            match listener.accept().await {
                Ok((stream, addr)) => {
                    tokio::spawn(async move {
                        AppServer::handle_connection(stream, addr).await;
                    });
                }
                Err(e) => {
                    crate::pylog!("[AppServer] ❌ accept 失败: {}", e);
                }
            }
        }
    }

    async fn handle_connection(stream: TcpStream, addr: std::net::SocketAddr) {
        let ws_stream = match AppServer::connect(stream).await {
            Ok(ws_stream) => ws_stream,
            Err(e) => {
                let msg = e.to_string();
                if msg.contains("401") || msg.contains("Unauthorized") {
                    crate::pylog!("[AppServer] ❌ 鉴权失败: {}", addr);
                } else {
                    crate::pylog!("[AppServer] ❌ 连接异常: {} ({})", addr, msg);
                }
                return;
            }
        };
        crate::pylog!("[AppServer] ✅ 已连接: {:?}", addr);
        let audio_input = is_audio_input_enabled();
        let peer = addr.to_string();
        match ws_stream {
            WsStream::Server(ws) => {
                DeviceHub::instance()
                    .run_session(ws, peer, audio_input)
                    .await;
            }
            WsStream::Client(ws) => {
                // Server path should not receive client-side streams; handle anyway.
                DeviceHub::instance()
                    .run_session(ws, peer, audio_input)
                    .await;
            }
        }
        crate::pylog!("[AppServer] ❌ 已断开连接: {}", addr);
    }
}
