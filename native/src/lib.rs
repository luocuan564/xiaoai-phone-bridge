use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::json;
use server::AppServer;

pub mod device_hub;
pub mod macros;
pub mod opus;
pub mod python;
pub mod server;
pub mod tts;

use device_hub::DeviceHub;

/// Default playback routing helpers used by TTS / speaker APIs.
pub async fn resolve_device(explicit: Option<String>) -> Option<String> {
    DeviceHub::instance()
        .resolve_device_id(explicit.as_deref())
        .await
}

pub async fn ensure_player_ready_for(device_id: &str) {
    DeviceHub::instance().ensure_player_ready(device_id).await;
}

#[pyfunction]
#[pyo3(signature = (data, device_id=None))]
fn on_output_data(
    py: Python,
    data: Py<PyBytes>,
    device_id: Option<String>,
) -> PyResult<Bound<PyAny>> {
    let bytes = data.as_bytes(py).to_vec();
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        let Some(id) = hub.resolve_device_id(device_id.as_deref()).await else {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "no speaker device connected",
            ));
        };
        hub.ensure_player_ready(&id).await;
        hub.send_stream(&id, "play", bytes)
            .await
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
        Ok(())
    })
}

#[pyfunction]
fn start_server(py: Python) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async {
        AppServer::run().await;
        Ok(())
    })
}

#[pyfunction]
#[pyo3(signature = (script, timeout_millis, device_id=None))]
fn run_shell(
    py: Python,
    script: String,
    timeout_millis: f64,
    device_id: Option<String>,
) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        let Some(id) = hub.resolve_device_id(device_id.as_deref()).await else {
            return Ok("run_shell error: no speaker device connected".to_string());
        };
        let res = hub
            .call_remote(
                &id,
                "run_shell",
                Some(json!(script)),
                Some(timeout_millis as u64),
            )
            .await;
        let result = match res {
            Err(e) => format!("run_shell error: {}", e),
            Ok(res) => match res.data {
                Some(data) => serde_json::to_string(&data).unwrap_or_else(|_| "{}".into()),
                None => "{}".into(),
            },
        };
        Ok(result)
    })
}

/// Stop the remote aplay process (interrupts PCM audio playback immediately).
#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn stop_playing(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        if let Some(id) = hub.resolve_device_id(device_id.as_deref()).await {
            hub.stop_play(&id).await;
        }
        Ok(())
    })
}

/// Restart the remote aplay process for audio playback.
#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn start_playing(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        if let Some(id) = hub.resolve_device_id(device_id.as_deref()).await {
            hub.mark_player_not_ready(&id).await;
            hub.ensure_player_ready(&id).await;
        }
        Ok(())
    })
}

/// Stop the remote arecord process (mutes the microphone).
#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn stop_recording(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        if let Some(id) = hub.resolve_device_id(device_id.as_deref()).await {
            let _ = hub.call_remote(&id, "stop_recording", None, None).await;
        }
        Ok(())
    })
}

/// Restart the remote arecord process (unmutes the microphone).
#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn start_recording(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let hub = DeviceHub::instance();
        if let Some(id) = hub.resolve_device_id(device_id.as_deref()).await {
            let _ = hub
                .call_remote(
                    &id,
                    "start_recording",
                    Some(json!({
                        "pcm": "noop",
                        "channels": 1,
                        "bits_per_sample": 16,
                        "sample_rate": 16000,
                        "period_size": 360,
                        "buffer_size": 1440,
                    })),
                    None,
                )
                .await;
        }
        Ok(())
    })
}

#[pyfunction]
fn list_devices(py: Python) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async {
        let devices = DeviceHub::instance().list_devices().await;
        let default_id = DeviceHub::instance().get_default_id().await;
        let list: Vec<serde_json::Value> = devices
            .into_iter()
            .map(|d| {
                json!({
                    "id": d.id,
                    "sn": d.sn,
                    "model": d.model,
                    "peer": d.peer,
                    "online": true,
                    "is_default": default_id.as_deref() == Some(d.id.as_str()),
                })
            })
            .collect();
        Ok(serde_json::to_string(&json!({
            "devices": list,
            "default_id": default_id,
        }))
        .unwrap_or_else(|_| "{\"devices\":[],\"default_id\":null}".into()))
    })
}

#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn set_default_device(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        let ok = DeviceHub::instance().set_default_id(device_id.clone()).await;
        Ok(ok)
    })
}

#[pyfunction]
fn get_default_device(py: Python) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async {
        Ok(DeviceHub::instance().get_default_id().await)
    })
}

/// Set temporary playback routing override (used by phone target speaker).
#[pyfunction]
#[pyo3(signature = (device_id=None))]
fn set_playback_device(py: Python, device_id: Option<String>) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async move {
        DeviceHub::instance()
            .set_playback_override(device_id)
            .await;
        Ok(())
    })
}

#[pyfunction]
fn get_playback_device(py: Python) -> PyResult<Bound<PyAny>> {
    pyo3_async_runtimes::tokio::future_into_py(py, async {
        Ok(DeviceHub::instance().get_playback_override().await)
    })
}

#[pymodule]
fn open_xiaoai_server(_py: Python, m: Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(start_server, &m)?)?;
    m.add_function(wrap_pyfunction!(on_output_data, &m)?)?;
    m.add_function(wrap_pyfunction!(run_shell, &m)?)?;
    m.add_function(wrap_pyfunction!(stop_playing, &m)?)?;
    m.add_function(wrap_pyfunction!(start_playing, &m)?)?;
    m.add_function(wrap_pyfunction!(stop_recording, &m)?)?;
    m.add_function(wrap_pyfunction!(start_recording, &m)?)?;
    m.add_function(wrap_pyfunction!(list_devices, &m)?)?;
    m.add_function(wrap_pyfunction!(set_default_device, &m)?)?;
    m.add_function(wrap_pyfunction!(get_default_device, &m)?)?;
    m.add_function(wrap_pyfunction!(set_playback_device, &m)?)?;
    m.add_function(wrap_pyfunction!(get_playback_device, &m)?)?;
    crate::opus::init_module(&m)?;
    crate::python::init_module(&m)?;
    crate::tts::init_module(&m)?;
    Ok(())
}
