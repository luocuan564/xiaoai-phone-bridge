# 手机输入 → OpenClaw 对话管线对接文档

> 修订：2026-07-25  
> 状态：**已落地** — 手机 Web 连续对话默认走 Bridge 内置 **豆包流式 ASR 2.0（SAUC）**，无需外部自建 ASR 服务。

## 基础设施

所有服务运行在 `192.168.x.x`：

| 服务 | 地址 | 用途 |
|------|------|------|
| Bridge | `:9092` (HTTP API) | 音箱播放、TTS、状态查询 |
| Bridge | `:4399` (WebSocket) | 音箱 Client 连接 |
| Bridge Phone Gateway | `:8767` (HTTPS + WSS) | 手机 Web 麦、唤醒/对话、选音箱 |
| OpenClaw Gateway | `127.0.0.1:18789` (WS) | Agent 对话 |
| 豆包流式 ASR 2.0 | `wss://openspeech.bytedance.com/api/v3/sauc/...` | Bridge 进程内直连（SAUC） |
| 豆包 TTS | Bridge 内置 / nekomomo 脚本 | 回复播报 |

运维：

```bash
cd ~/项目/xiaoai-phone-bridge
./scripts/bridge.sh start|stop|restart|status|logs
```

---

## 推荐路径（当前生产）：手机麦 → Bridge 内 ASR → OpenClaw → 音箱 TTS

```text
手机浏览器 (Phone Web :8767)
  → 唤醒词 KWS（手机侧）
  → PhoneVAD 收完整一句 PCM (16k mono)
  → ASRService (asr.model = doubao_stream)
       → 豆包 SAUC WebSocket（方案 A：整句切 200ms 包推流 → final 文本）
  → OpenClaw Agent
  → 所选音箱 TTS 播放
```

### 关键配置（`config.py`）

```python
"asr": {
    # 生产当前：豆包流式 2.0
    "model": "doubao_stream",
    # 本地备选: "sense_voice" / "paraformer" / "fire_red_asr"
    # 录音文件云端: "doubao"  → 使用 asr.doubao (AUC，与流式资源不可混用)

    "doubao_stream": {
        "app_key": "<火山 App ID>",
        "access_key": "<Access Token>",
        # 流式 2.0 小时版（已购资源）
        "resource_id": "volc.seedasr.sauc.duration",
        # 方案 A 推荐 nostream；整段推流后出 final
        "ws_url": "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream",
        "segment_duration_ms": 200,
        "send_interval_ms": 0,
        "request_timeout": 30,
    },
},

"openclaw": {
    # 音箱连续对话也要走 ASRService 时用 local_asr
    # xiaoai_asr 会接管小爱原生识别，不会使用 doubao_stream
    "input_mode": "local_asr",
    ...
},
```

实现文件：

| 模块 | 路径 |
|------|------|
| SAUC 客户端 | `core/services/audio/asr/doubao_stream.py` |
| 路由 | `core/services/audio/asr/service.py` |
| 手机对话 | `core/phone/conversation.py`（固定 PhoneVAD → `ASRService`） |
| 音箱 local_asr | `core/external_conversation.py` |

官方文档：[流式语音识别 WebSocket](https://www.volcengine.com/docs/6561/1354869)

### 资源类型对照（勿混用）

| 产品 | resource_id 示例 | Bridge 配置 |
|------|------------------|-------------|
| **流式 2.0（当前）** | `volc.seedasr.sauc.duration` | `asr.model=doubao_stream` + `asr.doubao_stream` |
| 录音文件极速版 | `volc.bigasr.auc_turbo` | `asr.model=doubao` + `asr.doubao` |
| 本地 SenseVoice | （无云资源） | `asr.model=sense_voice` |

---

## 路径 A（历史/外部集成）：录音文件 → 自行识别 → 再调 Bridge

> 手机 Web 管线**已不需要**这条。仅在「外部 App 自带录音、只想借 Bridge 播 TTS / 转发 Agent」时参考。

### A1. 外部 ASR（可选，非 Bridge 内置）

旧笔记曾使用 **录音文件 AUC flash**（与当前流式资源不同）：

```
# 仅作历史参考 — 需要录音文件类 resource，不能用 sauc.duration
POST .../api/v3/auc/bigmodel/recognize/flash
X-Api-Resource-Id: volc.bigasr.auc_turbo
```

若外部也要接**同一套流式 2.0 资源**，应对齐 Bridge 的 SAUC 协议，或复用本仓库 provider：

```python
from core.services.audio.asr.doubao_stream import DoubaoStreamASR

# pcm: int16 mono 16k
text = DoubaoStreamASR.asr(pcm_bytes, sample_rate=16000)
```

也可参考旁路项目 `doubao-asr2-openai-proxy`（OpenAI 兼容 HTTP → 内部 SAUC）。

### A2. 发给 OpenClaw（文字 → 回复）

**方式 1：通过 Bridge HTTP API 转发（最简单）**

```
POST http://192.168.x.x:9092/api/play/text
Content-Type: application/json

{"text": "小爱同学，让小秘书查天气"}
```

走 `before_wakeup` 中「让小秘书」等路由 → `send_to_openclaw_and_play_reply()`。

**方式 2：Bridge 进程内 OpenClaw 客户端**

```python
from core.openclaw import OpenClawManager

OpenClawManager.set_openclaw_session_key(
    "agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>"
)
reply = await OpenClawManager.send(text, wait_response=True)
```

### A3. TTS 合成 + 音箱播放

**方式 1：nekomomo 原版 TTS（克隆声线，音色最好）**

```bash
<tts-venv-python> \
  <openclaw-workspace>/skills/nekomomo-tts/doubao_ws_client.py \
  --appid <APP_ID> \
  --access-token <token> \
  --resource-id seed-icl-2.0 \
  --model seed-tts-2.0-expressive \
  --speaker S_<your-clone-voice-id> \
  --text "回复文字" \
  --context-texts '["用温柔慵懒的声线，像刚睡醒一样"]' \
  --audio-format mp3 \
  --sample-rate 24000 \
  --output /tmp/tts_output.mp3
```

**方式 2：Bridge 内置豆包 TTS**

```
POST http://192.168.x.x:9092/api/tts/doubao
Content-Type: application/json

{"text": "回复文字"}
```

**推音箱播放**：

```bash
curl -s -X POST \
  "http://192.168.x.x:9092/api/play/file?blocking=true" \
  -F "file=@/tmp/tts_output.mp3"
```

---

## 路径 B：文字直接 → OpenClaw

输入已是文字时，跳过 ASR：

```
POST http://192.168.x.x:9092/api/play/text
Content-Type: application/json

{"text": "让小秘书现在几点了"}
```

---

## 完整链路（当前手机 Web）

```python
# Bridge 内部（示意，非外部脚本）
async def phone_turn(pcm_16k_mono: bytes) -> None:
    # 1) 豆包流式 2.0（SAUC，方案 A）
    text = ASRService.asr(pcm_16k_mono, sample_rate=16000)
    if not text:
        return  # 空识别则继续听

    # 2) OpenClaw
    reply = await backend.send(text, wait_response=True)

    # 3) 所选音箱 TTS
    await play_tts_on_selected_speaker(reply)
```

外部若只接「录音文件 → 播报」，仍可：

```python
def process_text(text: str) -> None:
    # 调 Bridge HTTP 或 OpenClaw，再 TTS 到音箱
    ...
```

---

## 当前 Bridge 配置关键项

`~/项目/xiaoai-phone-bridge/config.py`：

```python
"asr": {
    "model": "doubao_stream",
    "doubao_stream": {
        "resource_id": "volc.seedasr.sauc.duration",
        "ws_url": "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream",
        ...
    },
}

"openclaw": {
    "url": "ws://127.0.0.1:18789",
    "input_mode": "local_asr",  # 音箱连续对话也用 ASRService
    "session_key": "agent:main:xiaoai-phone-bridge",
    # nekomomo session 示例:
    # agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>
}

# before_wakeup 路由（摘要）:
# "让小秘书xxx" → nekomomo 单次问答 + TTS
# "告诉小秘书xxx" → nekomomo fire-and-forget
# "召唤小秘书" / "你好小秘书" 等 → nekomomo 连续对话
```

日志中识别成功时可见：

```text
[ASR] Doubao stream ASR start ...
[ASR] Doubao stream ASR done ... text_len=N
```

---

## 排障速查

| 现象 | 排查 |
|------|------|
| 仍像本地 SenseVoice | `asr.model` 是否为 `doubao_stream`；是否重启过 Bridge |
| 音箱对话不走豆包 | `openclaw.input_mode` 是否为 `local_asr`（`xiaoai_asr` 不走 ASRService） |
| 鉴权/资源错误 | resource 必须是 `volc.seedasr.sauc.*`，不是 `auc_*` |
| `45000081` 等包超时 | `send_interval_ms` 调到 100–120；确认分包约 200ms |
| 手机无识别 | 看 `.run/bridge.log` 是否有 `Doubao stream ASR`；Phone 是否连上 `:8767` |

---

## 不需要重复实现的部分

- 音箱连接与播放管线（Bridge / `:4399`）
- OpenClaw 设备配对与 WS 管理
- 手机 Web 网关、PhoneVAD / PhoneKWS
- **ASR 管线**（已内置 `doubao_stream` SAUC；切回本地只需改 `asr.model`）
- TTS（内置豆包流式 + nekomomo 脚本）
- 路由与唤醒（`config.py` `before_wakeup` / 唤醒词）

更完整的运维说明见 [`docs/PHONE_DELIVERY.md`](docs/PHONE_DELIVERY.md)。
