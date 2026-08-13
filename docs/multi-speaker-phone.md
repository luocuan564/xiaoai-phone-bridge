# 多音箱 + 手机选播（方案 B 瘦身）

两台（或多台）小爱 client **同时连接** bridge；手机 WebUI **手动选择** 哪台播放 TTS/提示音。  
**不依赖音箱本地 KWS**（推荐 `AUDIO_INPUT_ENABLE=0`）。

## 架构

```text
客厅 client ──┐
              ├──► bridge :4399  DeviceHub（多连接）
卧室 client ──┘         │
                        │  TTS 按 target 路由
手机 WebUI ─────────────► :8767  选音箱 + 麦/唤醒
```

- 连接方向仍是 **音箱 client → bridge**（client 常驻、断线重连）。
- 手机选的是 **已在线 session 的播放目标**，不是替音箱发起连接。
- 目标离线时唤醒会报错，不会静默播到错误设备。

## 配置

`config.py`：

```python
"speakers": [
    {"id": "living", "name": "客厅", "sn": "你的客厅SN"},
    {"id": "bedroom", "name": "卧室", "sn": "你的卧室SN"},
],
```

`sn` 来自音箱 `micocfg_sn`（连接后 bridge 会自动读取）。  
不配 `speakers` 也能用：UI 显示 sn / 临时 peer id。

## 启动

```bash
# 推荐：手机输入 + 关闭音箱麦
OPENCLAW_ENABLE=1 PHONE_ENABLE=1 AUDIO_INPUT_ENABLE=0 API_SERVER_ENABLE=1 \
  uv run main.py
```

两台音箱 client 都指向同一 bridge，例如：

```bash
# 在各自音箱上
open-xiaoai-client ws://<bridge-ip>:4399
```

手机打开：`https://<bridge-ip>:8767/` → 下拉选音箱 → 说唤醒词。

## API

| 端点 | 说明 |
|------|------|
| `GET /api/speakers` | 设备列表 + default |
| `POST /api/speakers/default` | `{"id":"living"}` 设默认 |
| `GET /api/status` | 含 `data.speakers` / `data.phone` |

## 手机协议补充

| 方向 | type | 字段 |
|------|------|------|
| C→S | `hello` | 可选 `target_speaker` |
| C→S | `set_target_speaker` | `id` |
| C→S | `list_speakers` | — |
| S→C | `speakers` | `devices[]`, `target_speaker` |
| S→C | `error` | `speaker_offline` / `busy` |

对话进行中禁止切换目标音箱。

## 实现要点

| 层 | 内容 |
|----|------|
| Rust `device_hub.rs` | 并发 session、按 id 的 RPC/stream |
| `list_devices` / `set_playback_device` | Python 可调用 |
| `core/devices.py` | 配置名与 sn 映射 |
| PhoneSession | `target_speaker_id` + 路由 |
| PhoneConversation | 会话期间 `set_playback_device` |
