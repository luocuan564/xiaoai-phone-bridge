# 手机 Web 语音桥接 — 交付文档

> 交付日期：2026-07-23  
> 修订：2026-07-25（一键管理脚本、ASR 误识别抑制、多音箱点选；**ASR 切豆包流式 2.0 SAUC**）  
> 工作区：`<项目根目录>`  
> 相关设计：[`design-phone-web-ui.md`](./design-phone-web-ui.md) · 简要说明：[`phone-web-ui.md`](./phone-web-ui.md) · 多音箱：[`multi-speaker-phone.md`](./multi-speaker-phone.md)

本文面向日常运维与交接：如何启动、日常怎么维护、出问题怎么快速查。

---

## 1. 交付了什么

在原有 **小爱音箱 ↔ OpenClaw** 桥接之上，增加 **Android 手机浏览器 Web 输入**，并支持 **多台音箱同时在线、手机点选应答音箱**（方案 B 瘦身）：

| 能力 | 说明 |
|------|------|
| 手机唤醒 | 喊「你好小助手 / 小秘书」等 → **所选音箱**播提示音 → 进入连续对话 |
| 手机说话 | 手机麦录音 → **豆包流式 ASR 2.0**（`doubao_stream` / SAUC）→ OpenClaw Agent → **所选音箱**播 TTS |
| 手机再见 | 说「再见」或点按钮 → 播退出音 → 切断录音通道 |
| 两层 KWS | IDLE 只检唤醒词；对话中只检退出词，不重复唤醒 |
| 多音箱 | 多台 Client 同时连 `:4399`；WebUI 下拉选客厅/卧室；提示音/TTS/再见同台播放 |
| 音箱侧 | `PHONE_ENABLE=1` 时 **关闭音箱本地 KWS**，避免与手机抢「小助手/小秘书」；仍可用「小爱同学」原生链路 |
| TTS | 小助手：豆包官方 2.0 流式；小秘书：克隆声线 `S_<your-clone-voice-id>` + `seed-tts-2.0-expressive` 流式 + `context_texts` |
| 运维脚本 | `./scripts/bridge.sh` 一键 start/stop/restart/status/logs |
| 误识别抑制 | 提高 VAD 阈值、真实语音时长判定、ASR 后处理过滤；云端 `doubao_stream` 时不加载本地 SenseVoice |

**提示音与回复一律在所选小爱音箱播放**，手机页负责采集、选音箱与状态展示。  
**不依赖音箱麦 KWS**（推荐可关 `AUDIO_INPUT_ENABLE=0`；交付环境也可保持麦开但 KWS 仍跳过）。

### 1.1 当前现场音箱别名（config.py）

| 别名 id | 显示名 | SN | 备注 |
|---------|--------|-----|------|
| `living` | 客厅 | `SN_PLACEHOLDER_1` | 尾号 01247 |
| `bedroom` | 卧室 | `SN_PLACEHOLDER_2` | 尾号 80860 |

修改 `config.py` → `speakers` 列表即可改名/增删。

---

## 2. 系统拓扑（运维视角）

```text
Android Chrome (HTTPS :8767)
        │  WSS /ws · PCM 16k  +  GET /api/speakers
        │  下拉选 living / bedroom
        ▼
MainApp (xiaoai-phone-bridge)
  ├─ PhoneGateway          手机 TLS + 会话 + 同域音箱列表
  ├─ PhoneKWS / PhoneVAD   两层唤醒 / 端点检测
  ├─ ASRService            默认 doubao_stream（SAUC 流式 2.0）+ 文本过滤
  ├─ OpenClawManager       Agent 对话
  ├─ DeviceHub (native)    多音箱并发连接与按设备播放
  ├─ Doubao TTS 流式       合成并播到「目标音箱」
  └─ :4399 AppServer       多 Client 同时在线
        ▲
客厅 Client ──┐
              ├──► :4399
卧室 Client ──┘
        │
OpenClaw Gateway  127.0.0.1:18789
API Server        0.0.0.0:9092（可选）
```

| 端口 | 服务 | 说明 |
|------|------|------|
| **8767** | Phone HTTPS + WSS | 手机页面、音频上行、`/api/speakers` |
| **4399** | 音箱 WebSocket（**多连接**） | 各音箱 Client 都连此端口 |
| **9092** | HTTP API | 状态、远程播放、`/api/speakers`（可选） |
| **18789** | OpenClaw | 本机 Agent 网关 |

本机局域网地址示例：`192.168.x.x`（以实际为准）。

**连接方向**：音箱 Client **主动**连 bridge `:4399`（断线重连）；bridge **不**主动拨音箱。  
手机选音箱 = 选「已在线 session 的播放目标」，不是替音箱发起连接。

---

## 3. 启动方法

### 3.1 依赖前提

1. **OpenClaw Gateway** 已在本机运行（`127.0.0.1:18789`）。
2. **各小爱音箱 Client** 均配置同一 bridge 地址（`ws://<主机IP>:4399`），并保持运行。
3. Python 环境：项目目录下 `.venv`（`uv` / maturin 已装好）。
4. 模型文件存在：`core/models/`（KWS encoder/decoder/joiner、`silero_vad.onnx`、SenseVoice 等）。
5. 豆包 TTS 凭据：`config.py` → `tts.doubao.app_id` / `access_key`。
6. 加载 `onnxruntime` 动态库（`bridge.sh` 启动时会自动设置；手动启动见下）。

手动补 `LD_LIBRARY_PATH`（仅在不用 `bridge.sh` 时需要）：

```bash
export LD_LIBRARY_PATH=".venv/lib/python3.12/site-packages/onnxruntime/capi:${LD_LIBRARY_PATH:-}"
```

若曾出现 `libonnxruntime.so: cannot open shared object file`，在 capi 目录补符号链接：

```bash
cd .venv/lib/python3.12/site-packages/onnxruntime/capi
ln -sf libonnxruntime.so.1.23.2 libonnxruntime.so   # 版本号以目录内实际文件为准
```

### 3.2 推荐：一键管理脚本（交付默认）

在项目根目录：

```bash
cd <项目根目录>

# 首次：复制环境模板（可改开关）
cp -n scripts/bridge.env.example scripts/bridge.env
# 按需编辑 scripts/bridge.env

./scripts/bridge.sh start      # 后台启动
./scripts/bridge.sh status     # 完整状态
./scripts/bridge.sh logs -f    # 跟踪日志
./scripts/bridge.sh restart    # 重启
./scripts/bridge.sh stop       # 停止
```

根目录 `./run.sh` 会转发到同一脚本（无参数时默认 `status`）。

| 命令 | 作用 |
|------|------|
| `start` | 后台启动（`nohup`），写 PID/日志到 `.run/` |
| `start --sync` | 启动前 `uv sync` |
| `start --fg` / `run` | 前台运行（Ctrl+C 退出） |
| `stop` | 优雅停止（SIGTERM → 必要时 SIGKILL）；按项目 cwd 识别进程，**避免**盲杀 `main.py` |
| `restart` | 先 stop 再 start |
| `status` / `status -v` | 进程、开关、端口、健康检查、config 摘要（`-v` 附最近日志） |
| `logs [-f] [-n N]` | 查看 / 跟踪 `.run/bridge.log` |
| `env` | 显示即将用于 start 的开关 |
| `help` | 帮助 |

**运行时文件（gitignore）：**

| 路径 | 说明 |
|------|------|
| `scripts/bridge.env` | 本地启动开关（勿提交） |
| `.run/bridge.pid` | 进程 PID |
| `.run/bridge.log` | 后台日志 |
| `.run/launch.env` | 上次 `start` 记录的环境摘要 |

**`status` 会显示：**

- 进程：PID、运行时长、内存  
- 功能开关：优先读**运行中进程**的环境变量（ON/OFF）  
- 端口：4399 / 9092 / 8767 / 18789 是否 LISTEN  
- 健康：`/api/health`、`/api/speakers`（客厅/卧室是否在线）  
- `config.py` 摘要：VAD/ASR、OpenClaw、TTS、phone、音箱别名、身份文件、豆包凭据  

### 3.3 环境变量与 bridge.env

交付默认写在 `scripts/bridge.env`（无文件时脚本内置相同默认）：

| 环境变量 | 作用 | 交付默认 |
|----------|------|----------|
| `OPENCLAW_ENABLE=1` | 连接 OpenClaw | **必开**（对话后端） |
| `PHONE_ENABLE=1` | 手机 Web 网关 + 关音箱 KWS | **必开** |
| `API_SERVER_ENABLE=1` | HTTP API `:9092` | 建议开 |
| `API_SERVER_HOST=0.0.0.0` | API 监听所有网卡 | 局域网访问时需要 |
| `API_SERVER_PORT` | API 端口 | `9092` |
| `AUDIO_INPUT_ENABLE` | 音箱麦 VAD | 默认可开；`PHONE=1` 时 KWS 仍跳过 |
| `XIAOZHI_ENABLE` | 小智 AI | 交付场景通常关 |
| `OPENAI_ENABLE` | OpenAI 兼容后端 | 交付场景通常关 |

临时覆盖示例：

```bash
PHONE_ENABLE=0 ./scripts/bridge.sh start
```

### 3.4 手动启动（不推荐，仅排障）

```bash
cd <项目根目录>

export LD_LIBRARY_PATH=".venv/lib/python3.12/site-packages/onnxruntime/capi:${LD_LIBRARY_PATH:-}"
export OPENCLAW_ENABLE=1
export PHONE_ENABLE=1
export API_SERVER_ENABLE=1
export API_SERVER_HOST=0.0.0.0

.venv/bin/python main.py
# 或: nohup .venv/bin/python main.py >> .run/bridge.log 2>&1 &
```

首次装依赖 / 缺模型时，仍可用旧入口（会 `uv sync` 并尝试下模型）：

```bash
OPENCLAW_ENABLE=1 PHONE_ENABLE=1 API_SERVER_ENABLE=1 API_SERVER_HOST=0.0.0.0 \
  ./scripts/start.sh
```

### 3.5 启动成功标志

日志中应出现类似（`./scripts/bridge.sh logs` 或 `.run/bridge.log`）：

```text
[Main] Phone Web UI: 启用
[AppServer] ✅ 已启动(多设备): "0.0.0.0:4399"
[MainApp] Audio input enabled (VAD started; speaker KWS skipped — custom wake words are phone-only)
  # 或 AUDIO_INPUT_ENABLE=0 时无音箱 VAD 行
[PhoneGateway] PhoneGateway HTTPS+WSS at https://0.0.0.0:8767 (ws path /ws)
[OpenClaw] Connected to ws://127.0.0.1:18789
[AppServer] ✅ 已连接: <音箱IP>
[DeviceHub] device identified id=SN_PLACEHOLDER_1 ...
[DeviceHub] device identified id=SN_PLACEHOLDER_2 ...
[ASR] 语音识别服务启动 (模型=sense_voice, ..., language=zh)
```

自检（或直接 `./scripts/bridge.sh status`）：

```bash
./scripts/bridge.sh status

# 或手动
ss -tlnp | grep -E '8767|9092|4399|18789'
curl -s http://127.0.0.1:9092/api/health
curl -s http://127.0.0.1:9092/api/speakers | python3 -m json.tool
curl -sk https://127.0.0.1:8767/api/speakers | python3 -m json.tool
curl -s http://127.0.0.1:9092/api/status | python3 -m json.tool
```

期望 `devices` 中客厅/卧室 `online: true`。

### 3.6 手机访问

1. 手机与主机同一局域网。  
2. Chrome 打开：`https://<主机IP>:8767/`  
   例：`https://192.168.x.x:8767/`  
3. **首次必须信任自签证书**（高级 → 继续访问）。  
   证书默认：`~/.cache/xiaoai-phone-bridge/phone-tls/{cert,key}.pem`  
4. 页面加载后应出现 **应答音箱** 下拉（客厅 / 卧室）；**不必先开麦**也会拉列表。  
5. **先选音箱**，再点 **「开启麦克风」** → 允许权限。  
6. 说 **「你好小助手」** 或 **「小秘书」** 唤醒。

### 3.7 停止 / 重启

```bash
./scripts/bridge.sh stop
./scripts/bridge.sh restart
# 或
./scripts/bridge.sh restart --sync   # 顺带同步依赖
```

**不要**用含「main.py」的 `pgrep -f` / `pkill -f` 盲杀（容易误伤编辑器或其它终端）。脚本按「项目目录 cwd + main.py」识别进程。

改 `config.py` 中部分项支持热重载；**TTS / phone 端口 / speakers 别名 / VAD·ASR / 重大开关建议重启进程**。

改动了 `native/`（含 `device_hub.rs`）后需要：

```bash
uv run maturin develop --release
./scripts/bridge.sh restart
```

### 3.8 关键词文件（首次或改唤醒词后）

```bash
PHONE_ENABLE=1 OPENCLAW_ENABLE=1 .venv/bin/python -c "
from core.utils.config_loader import ensure_config_module_loaded
ensure_config_module_loaded()
from core.services.audio.kws.keywords import main
raise SystemExit(main())
"
```

生成：

- `core/models/keywords.txt` — 唤醒词  
- `core/models/exit_keywords.txt` — 退出词（不含「打断」）

---

## 4. 日常使用说明

### 4.1 标准对话（指定音箱）

| 步骤 | 操作 | 预期 |
|------|------|------|
| 1 | 手机打开页面 | 下拉出现客厅/卧室（在线） |
| 2 | 选择应答音箱 | 选择写入 localStorage；服务端预绑定播放目标 |
| 3 | 开麦 | 状态：等待唤醒 |
| 4 | 「你好小助手」/「小秘书」 | **所选音箱**播唤醒音 → 滴 → 进入监听 |
| 5 | 说内容 | ASR → Agent → **所选音箱**流式 TTS |
| 6 | 「再见」或点再见 | **所选音箱**退出音 → 回 IDLE |

- TTS 播放中手机上行 **硬静音**；打断用页面 **打断** 按钮。  
- 对话进行中 **不可切换** 音箱（下拉禁用）；需先再见再换。  
- 小助手默认 Agent：`main`；小秘书：`nekomomo`（克隆声线）。  
- 进入监听后请稍等约 0.15s 再说话（开麦保护窗，抑制底噪误识别）。

### 4.2 多音箱要点

| 项 | 说明 |
|----|------|
| Client | 客厅、卧室 **都** 连同一 `ws://bridge:4399` |
| 播放条件 | 目标音箱 Client **必须在线**；离线则唤醒报错，不会静默播到另一台 |
| 默认音箱 | DeviceHub `default_id`（通常先连上的那台）；手机选择用 **playback override**，不依赖 default |
| 提示音路由 | 在 `before_wakeup` 之前绑定目标，避免「提示音在客厅、TTS 在卧室」 |

### 4.3 音箱侧（并行）

| 方式 | 行为 |
|------|------|
| 「小爱同学」 | 仍走小爱原生；可「召唤小助手/小秘书」「让小助手…」等（`before_wakeup`） |
| 对音箱喊「你好小助手」 | **不响应**（音箱 KWS 已关） |

### 4.4 当前 TTS 分工（交付配置）

| Agent | 音色 | 资源 / 模型 | 情感 |
|-------|------|-------------|------|
| 小助手 `main` | `zh_female_vv_uranus_bigtts` | `seed-tts-2.0` 流式 PCM | `tts_context_texts` / `agent_tts_contexts.main` |
| 小秘书 `nekomomo` | 克隆 **`S_<your-clone-voice-id>`** | **`seed-icl-2.0`** + **`seed-tts-2.0-expressive`** | `agent_tts_contexts.nekomomo` → additions.context_texts |

配置入口：`config.py` → `tts.doubao` / `openclaw.tts_*` / `agent_tts_*`。

### 4.5 手机 ASR 误识别（已加固，可调）

现象曾出现：唤醒后还没说话就识别出 `the.` / `the.yaeh.` 等英文碎片。

**已做处理（2026-07-25）：**

| 层 | 措施 | 配置键 |
|----|------|--------|
| PhoneVAD | 阈值提高；只统计**真实语音**时长；onset 连续语音才开段 | `vad.threshold`、`min_speech_duration`、`min_speech_onset_ms` |
| KWS 门控 | 与对话 VAD 解耦，避免提高阈值后漏唤醒 | `kws.vad_threshold` |
| 开麦 | unmute 后短暂丢弃音频（AGC/底噪） | `phone.uplink_settle_ms` |
| SenseVoice | 默认中文语种，减少英文幻觉 | `asr.language`（默认 `zh`） |
| 后处理 | 过滤短英文噪声 / 纯标点 / 已知幻觉词 | `asr.require_cjk`、`max_non_cjk_chars` |

交付默认（`config.py`）：

```text
vad.threshold            = 0.35
vad.min_speech_duration  = 400 ms   # 仅真实语音帧
vad.min_speech_onset_ms  = 96
kws.vad_threshold        = 0.15
phone.uplink_settle_ms   = 150
asr.language             = zh
asr.require_cjk          = true
```

仍偏灵敏时：把 `vad.threshold` 调到 `0.45~0.5` 后 `./scripts/bridge.sh restart`。  
需要多语自由说英文时：`asr.language=auto` 且可酌情 `require_cjk=false`。

---

## 5. 日常维护

### 5.1 建议巡检（每日或使用前）

```bash
./scripts/bridge.sh status

# 等价手工命令
ss -tlnp | grep -E '8767|9092|4399|18789'
curl -s http://127.0.0.1:9092/api/speakers | python3 -m json.tool
curl -s http://127.0.0.1:9092/api/health
curl -s http://127.0.0.1:9092/api/status | python3 -m json.tool
# data.phone：手机是否连接、state/layer/target_speaker
# data.speakers：在线列表
```

### 5.2 日志

| 来源 | 位置 |
|------|------|
| **交付推荐（bridge.sh）** | `.run/bridge.log` |
| 旧习惯路径 | `/tmp/open-xiaoai-phone.log`（若曾手动 nohup 到此） |
| 前台运行 | 标准输出 |

```bash
./scripts/bridge.sh logs -n 100
./scripts/bridge.sh logs -f
```

有用关键字：

```bash
grep -E 'PhoneGateway|DeviceHub|phone playback target|PhoneKWS|PhoneVAD|ASR|Doubao TTS|Sending stream|ERROR|OpenClaw.*Connected|force_idle|已连接|identified|丢弃可疑 ASR' .run/bridge.log | tail -80
```

**选卧室唤醒时正常应类似：**

```text
[Wakeup] phone playback target bound: bedroom
[play_random_sound] ...   # 仅卧室出声
[Phone OpenClaw Conv] 进入手机 OpenClaw 连续对话 target=bedroom
```

**空识别被过滤时（正常，不进 Agent）：**

```text
[ASR] 丢弃可疑 ASR 结果: 'the.yaeh.'
```

### 5.3 配置热重载与重启策略

| 变更类型 | 建议 |
|----------|------|
| 唤醒词列表 | 改 `config.py` → 重生 keywords → **重启** |
| `speakers` 别名 | 改 config；**重启更稳**（列表接口会读配置） |
| TTS 音色 / context | 改 config；**重启更稳** |
| VAD / ASR 误识别参数 | 改 config；**重启** |
| `scripts/bridge.env` 开关 | **restart** 后生效 |
| 证书损坏 | 删 `~/.cache/xiaoai-phone-bridge/phone-tls/*` 后重启（会重签） |
| 依赖 / native 扩展 | `maturin develop --release` + 重启 |

### 5.4 磁盘与临时文件

- 自签证书：`~/.cache/xiaoai-phone-bridge/phone-tls/`  
- 唤醒/退出音：项目内 `sounds/{lobster,nekomono}/{wake,exit}/`（已自旧目录迁入）  
- 运行时：`.run/`（pid / 日志 / launch.env）

### 5.5 备份建议

至少备份：

- `config.py`（含 `speakers` 与 TTS/OpenClaw 凭据）  
- `scripts/bridge.env`（本地启动开关）  
- OpenClaw 设备身份：`openclaw/identity/device.json`（勿提交 git）  
- `sounds/` 唤醒/退出 wav  
- 克隆音色 ID / 豆包 App 凭据（勿提交到公开仓库）

### 5.6 已知原型文件（勿与正式服务混跑）

根目录遗留实验代码，**生产勿启动**（会占 8767）：

- `phone_server.py` / `phone_server2.py` / `phone_server3.py`  
- 根目录 `phone.html`  

正式 UI：`core/assets/phone/index.html`。

---

## 6. 故障速查

### 6.1 启动类

| 现象 | 可能原因 | 处理 |
|------|----------|------|
| `libonnxruntime.so` 找不到 | LD 路径 / 缺 so 链接 | 用 `bridge.sh` 启动；或见 §3.1 |
| 8767 被占用 | 旧 `phone_server3` 或其它 main | `ss -tlnp \| grep 8767` → `./scripts/bridge.sh stop` 或杀掉占用 |
| OpenClaw 连不上 | Gateway 未起 / token 错 | 查 18789；核对 `openclaw.url` / `token` |
| 音箱不连 | Client 离线 / 4399 未起 | 查 `AppServer 已连接` + `DeviceHub identified`；重启 Client |
| 只见一台音箱 | 另一台 Client 未起或指错 IP | 两台都 `ws://bridge:4399`；`/api/speakers` 核对 |
| `PHONE_ENABLE` 无效 | 未设环境变量 | 查 `scripts/bridge.env` 或 `status` 中开关来源 |
| 本地 ASR 起不来 | 模型目录缺失 | 检查 `core/models/sherpa-onnx-sense-voice-...` |
| start 后立刻退出 | 依赖/配置错误 | `./scripts/bridge.sh logs -n 80` |

### 6.2 手机页面 / 麦克风 / 下拉

| 现象 | 可能原因 | 处理 |
|------|----------|------|
| 打不开页面 | IP 错 / 防火墙 / 服务未起 | ping 主机；确认 8767 listen |
| 证书警告无法继续 | 未点高级继续 | 浏览器信任自签；或换 mkcert |
| 无麦克风权限 | HTTP 或拒绝授权 | **必须 HTTPS**；系统设置允许麦 |
| 下拉为空 | 旧缓存 HTML / 无音箱在线 | 硬刷新；`curl -sk https://host:8767/api/speakers` |
| 下拉来回跳 | 旧版用 default 覆盖选择 | 当前已修：用户选择优先；确认已部署新 `index.html` |
| 连接后马上断 | 第二台手机抢连（max_sessions=1） | 只保留一台；或先断旧连接 |

### 6.3 唤醒 / 对话 / 路由 / 识别

| 现象 | 可能原因 | 处理 |
|------|----------|------|
| 提示音在客厅、TTS 在卧室 | 旧版未在 before_wakeup 前绑定 | 查日志是否有 `phone playback target bound: bedroom`；升级重启 |
| 选卧室仍全在客厅 | 未真正 set_target / 卧室离线 | 页面是否显示卧室；`/api/status` 的 `target_speaker` |
| 目标离线报错 | 卧室 Client 掉线 | 恢复 Client；列表应变 online |
| 说完唤醒词要再「嘿」一下才触发 | 旧版 KWS 无静音 hangover | 当前版本已修；确认已重启新进程 |
| 音箱也抢唤醒 | 未开 `PHONE_ENABLE` 或旧进程 | 确认日志有 `speaker KWS skipped` |
| 说再见不播退出音 | 旧 bug：CancelledError 跳过 after_wakeup | 当前已修；查 `Playing exit prompt` |
| 还没说话就识别 `the.` / 乱码英文 | 底噪 + SenseVoice 幻觉 | 已加固；仍出现则提高 `vad.threshold`，看日志是否「丢弃可疑 ASR」 |
| 说中文却一直无反应 | VAD 过严 / 开麦后立刻说话被 settle 丢掉 | 略降 threshold；开麦后等半拍再讲；查 `PhoneVAD` DEBUG |

### 6.4 TTS

| 现象 | 可能原因 | 处理 |
|------|----------|------|
| 听起来像小爱原生 | 豆包失败回退 | 搜 `ERROR` / `Fallback` / `InvalidModel` |
| 小秘书声音平、无情感 | 未用 expressive / context 未进 additions | 日志必须有 `model=seed-tts-2.0-expressive` 且 `additions` 含 `context_texts` |
| 小秘书首包极慢 | 仍走 `custom_script` | `agent_tts_speakers.nekomomo` 应为 `S_<your-clone-voice-id>` |
| 流式中断 cancelled | 用户再见/打断 | 正常；非故障 |

### 6.5 一键自检清单

```text
[ ] OpenClaw 18789 listen
[ ] bridge 在跑：./scripts/bridge.sh status 显示运行中
[ ] 8767/4399/9092 listen
[ ] 日志：已启动(多设备)、PhoneGateway、OpenClaw Connected
[ ] /api/speakers：客厅 + 卧室 online
[ ] 日志：speaker KWS skipped（PHONE 模式）
[ ] 手机 HTTPS 下拉有客厅/卧室，硬刷新不闪回
[ ] 选卧室唤醒：日志 bound: bedroom，仅卧室出声
[ ] 小助手/小秘书 TTS 日志正确；再见 Playing exit prompt
[ ] 静音环境不误触发 Agent（无 the.yaeh 类幻觉进对话）
```

---

## 7. 关键路径速查

| 用途 | 路径 |
|------|------|
| 入口 | `main.py` |
| **一键运维** | `scripts/bridge.sh`、`scripts/bridge.env.example` |
| 兼容入口 | `run.sh` → `bridge.sh` |
| 配置（含 speakers / VAD / ASR） | `config.py` |
| 设备列表 / 别名映射 | `core/devices.py` |
| 手机模块 | `core/phone/` |
| 手机 UI | `core/assets/phone/index.html` |
| PhoneVAD | `core/phone/vad.py` |
| ASR 路由 / 豆包流式 | `core/services/audio/asr/service.py`、`doubao_stream.py` |
| ASR 幻觉过滤 | `core/services/audio/asr/filter.py` |
| 多连接 DeviceHub | `native/src/device_hub.rs` |
| 音箱 WS 服务 | `native/src/server.rs` |
| OpenClaw / TTS | `core/openclaw.py` |
| 豆包 TTS Python | `core/services/tts/doubao.py` |
| 豆包 TTS 流式（Rust） | `native/src/tts/doubao.rs` |
| 关键词生成 | `core/services/audio/kws/keywords.py` |
| 模型 | `core/models/` |
| 唤醒/退出音 | `sounds/{lobster,nekomono}/`（相对仓库根） |
| OpenClaw 设备身份 | `openclaw/identity/device.json`（gitignore，本地保留） |
| TLS 缓存 | `~/.cache/xiaoai-phone-bridge/phone-tls/` |
| 运行日志 / PID | `.run/bridge.log`、`.run/bridge.pid` |

---

## 8. 安全注意

- 手机网关默认 `0.0.0.0:8767`，**信任局域网**场景；勿直接暴露公网。  
- 可选 `phone.auth_token`：非空时 hello 必须带 token。  
- `config.py` / `scripts/bridge.env` 内可能含 token、豆包 key，**勿提交到公开仓库**（`bridge.env` 已 gitignore）。  
- 自签证书仅适合家庭/内网。

---

## 9. 验收标准（交付抽检）

1. 两台 Client 同时在线：`GET /api/speakers` 客厅、卧室均为 online。  
2. 手机选 **客厅** → 唤醒小助手 → 提示音/问答/再见 **仅客厅**。  
3. 手机选 **卧室** → 同上 **仅卧室**（提示音不得先从客厅出）。  
4. 下拉选择稳定，不周期性跳回另一台。  
5. 手机唤醒小秘书 → 克隆声 + 情感指令生效（日志含 expressive + context_texts）。  
6. 对音箱喊「你好小助手」不触发；「小爱同学」仍可用。  
7. 进程重启后上述仍成立。  
8. `./scripts/bridge.sh status` 能正确显示开关与音箱在线状态。  
9. 静音/底噪环境唤醒后，不把 `the.` / `yaeh` 类幻觉送进 OpenClaw。

---

## 10. 变更与联系

- 架构细节与 PR 拆分见：`docs/design-phone-web-ui.md`  
- 多音箱实现说明：`docs/multi-speaker-phone.md`  
- 豆包 API 备忘：`docs/doubao-tts-api.md`、`docs/doubao-clone-api.md`  

### 10.1 2026-07-25 修订摘要

| 项 | 说明 |
|----|------|
| 运维 | 新增 `scripts/bridge.sh` 启停状态与完整 status；`run.sh` 转发 |
| ASR 误识别 | PhoneVAD 真实语音时长 + onset；默认 threshold 0.35；SenseVoice `zh`；`filter.py` 幻觉过滤；开麦 settle |
| 配置 | `kws.vad_threshold`、`asr.language/require_cjk`、`phone.uplink_settle_ms` 等 |
| 文档 | 本文同步为 bridge.sh 优先运维路径 |

若故障不在上表，优先提供：

1. `./scripts/bridge.sh status -v` 全文（或启动命令与环境变量）  
2. `.run/bridge.log` 近 100 行（含 `ERROR` / `DeviceHub` / `phone playback` / `Doubao` / `Phone` / `ASR`）  
3. `ss -tlnp`、`curl /api/speakers`、`curl /api/status` 输出  
