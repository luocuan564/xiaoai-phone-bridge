# 部署指南

> 本文面向「拿到本仓库代码后，从零部署到一台新机器」的场景。
>
> ⚠️ **本仓库是脱敏公开版**：所有密钥已清空、设备身份 / 模型 / 依赖均未包含，需要按下文补齐后才能跑起来。
> 音箱侧 Client 端的刷机与安装不在本文范围内，请先参照 [README 快速开始](../README.md#-快速开始) 完成。

## 部署流程概览

1. 准备环境（uv、Rust、系统库、外部服务账号）
2. 安装依赖（`uv sync`，自动编译 Rust 扩展）
3. 下载 AI 模型（仅启用小智 / OpenClaw `local_asr` 时需要）
4. 配置 `config.py`（本副本密钥均为空，需自己填）
5. 启动服务并验证

---

## 1. 准备

### 1.1 硬件与音箱

- Linux 主机（x86_64 或 aarch64），建议内存 2GB 以上
- 已刷机并安装 Client 端的小爱音箱（详见 README「快速开始」的刷机与 Client 安装链接）

### 1.2 软件依赖

- Python ≥ 3.12（`uv` 会自动管理）
- `uv`（Python 包管理器）
- Rust 工具链（编译 `native/` 下的 PyO3 扩展）
- Linux 系统库：`pkg-config`、`patchelf`、`libasound2-dev`、`portaudio19-dev`

Ubuntu / Debian 安装命令：

```bash
# uv
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc   # 或 ~/.zshrc
uv --version

# Rust
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
source ~/.cargo/env
rustc --version

# 系统库
sudo apt update
sudo apt install -y pkg-config patchelf libasound2-dev portaudio19-dev
```

### 1.3 外部服务账号（按需）

| 服务 | 用途 | 需要的凭据 |
|------|------|-----------|
| 火山引擎豆包 | TTS 语音合成、云端 ASR | `app_id` / `app_key` / `access_key` |
| OpenClaw | Agent 对话网关 | 网关地址 + 认证 token |
| 小智 AI | 小智连续对话 | 服务端地址、验证码 |

不需要的功能可以不配置，对应开关关闭即可（见第 5 节）。

---

## 2. 安装依赖

```bash
cd xiaoai-phone-bridge
uv sync
```

`uv sync` 会同时安装 Python 依赖并自动编译 Rust 原生扩展（`open_xiaoai_server`），首次约 3-10 分钟。

验证原生扩展加载成功：

```bash
uv run python -c "import open_xiaoai_server; print('✓ Rust 扩展加载成功')"
```

---

## 3. 下载 AI 模型（可选）

**仅小爱模式不需要任何模型**；启用小智 AI 或 OpenClaw / OpenAI 兼容服务连续对话使用 `local_asr` 时需要。

```bash
# 约 582MB
wget https://github.com/coderzc/xiaoai-phone-bridge/releases/download/vad-kws-asr-models/models.tar.gz
tar -xzf models.tar.gz -C core/models/
rm models.tar.gz
```

按运行模式精简：

| 运行模式 | 需要的模型 |
|---------|-----------|
| 仅小爱（默认） | 不需要 |
| 小智 AI | VAD + KWS + ASR（全部） |
| OpenClaw + `local_asr` | VAD + KWS + ASR（全部） |
| OpenClaw + `xiaoai_asr` | VAD + KWS（可删掉 `sherpa-onnx-*` ASR 目录） |

模型完整清单见 `docs/NEW_MACHINE_SETUP.md` 第 4.3 节。

---

## 4. 配置 config.py

本副本的 `config.py` 已脱敏，密钥均为空。打开文件按需填写：

| 配置项 | 位置 | 说明 |
|--------|------|------|
| 豆包 TTS | `tts.doubao.app_id` / `access_key` | 留空则豆包 TTS 不可用（OpenClaw 可改用小爱原生 TTS） |
| 云端 ASR | `asr.doubao.app_key` / `access_key`、`asr.doubao_stream.app_key` / `access_key` | 留空则只能用本地 Sherpa ASR |
| OpenClaw 网关 | `openclaw.url` / `openclaw.token` | token 留空连不上 OpenClaw；url 默认 `ws://127.0.0.1:18789` |
| 音箱序列号 | `speakers[].sn` | 必须填真实 `micocfg_sn`，否则音箱注册不上 |
| 小智设备 ID | `xiaozhi.DEVICE_ID` | 留空自动生成 |
| 唤醒词 | `before_wakeup()` | 当前为示例词「小助手 / 小秘书 / 小精灵 / 小智」，请改成自己的 |
| OpenClaw 设备身份 | `openclaw.identity_path` | **无需配置**，首次运行自动生成 Ed25519 密钥到 `openclaw/identity/device.json` |

> ⚠️ **OpenClaw 设备身份注意**：首次运行生成的是全新密钥对，OpenClaw 服务端会将其视为新设备；若服务端有设备白名单 / 授权机制，需要对新设备重新授权。想复用旧身份，可从旧机器拷贝 `openclaw/identity/device.json`。

---

## 5. 启动

### 5.1 功能开关（环境变量）

| 变量 | 说明 | 默认 |
|------|------|------|
| `XIAOZHI_ENABLE` | 启用小智 AI | 关 |
| `OPENCLAW_ENABLE` | 启用 OpenClaw | 关 |
| `OPENAI_ENABLE` | 启用 OpenAI 兼容服务 | 关 |
| `PHONE_ENABLE` | 启用手机 Web 语音桥接（自动关闭音箱本地 KWS） | 关 |
| `API_SERVER_ENABLE` | 启用 HTTP API | 关 |
| `AUDIO_INPUT_ENABLE` | 启用音频输入（关掉后小智 / KWS / local_asr 不可用） | 开 |
| `API_SERVER_HOST` / `PORT` | API 监听地址 / 端口 | `127.0.0.1` / `9092` |
| `OPEN_XIAOAI_TOKEN` | Client 鉴权 token（与音箱端一致） | 不鉴权 |
| `CONFIG_PATH` | 自定义配置文件路径 | `./config.py` |

### 5.2 方式一：一键运维脚本（推荐）

```bash
cp scripts/bridge.env.example scripts/bridge.env
$EDITOR scripts/bridge.env   # 按需打开功能开关

./scripts/bridge.sh start    # 启动
./scripts/bridge.sh status   # 查看状态
./scripts/bridge.sh logs     # 查看日志
```

其他子命令：`stop` / `restart` / `run` / `env` / `help`。

### 5.3 方式二：直接启动

```bash
# 仅小爱（默认，不需要模型）
uv run main.py

# 小智 + OpenClaw + API Server
XIAOZHI_ENABLE=1 OPENCLAW_ENABLE=1 API_SERVER_ENABLE=1 uv run main.py
```

### 5.4 Docker（可选）

参考 README「Docker Compose」章节：解压模型到 `./models`，修改 `config.py` 与 `docker-compose.yml` 后 `docker compose up -d`。`docker-compose.yml` 已挂载 `config.py`、`openclaw/`、`models/`。

---

## 6. 验证部署

```bash
# 健康检查
curl http://127.0.0.1:9092/api/health

# 设备状态
curl http://127.0.0.1:9092/api/status
```

无音箱冒烟测试（需先配置豆包密钥）：

```bash
uv run python tests/test_tts_stream.py
```

OpenClaw 连通性测试：

```bash
uv run python tests/test_openclaw_live_connectivity.py
```

---

## 7. 常见问题

| 现象 | 原因 / 处理 |
|------|-----------|
| `import open_xiaoai_server` 失败 | Rust 扩展未编译成功；确认 Rust 工具链完整后重新 `uv sync` |
| 启动报 KWS 初始化失败 | 模型缺失或路径不对；按第 3 节补齐 `core/models/` |
| 唤醒词无响应 | 确认 `AUDIO_INPUT_ENABLE=1`、模型齐全、录音通道正常（停止录音后必须恢复） |
| OpenClaw 连不上 | 检查 `openclaw.url` / `token`，确认服务端已授权新设备身份 |
| 豆包 TTS 无声 | 检查 `tts.doubao.app_id` / `access_key`；先跑 `tests/test_tts_stream.py` 定位 |
| 多音箱只注册上一台 | `speakers[].sn` 未填真实 `micocfg_sn` |
| 更多问题 | 见 README「常见问题」章节 |

---

## 8. 安全提醒

- 本副本已移除 `.git` 历史与全部敏感信息；发布到公开仓库前先 `git init`，且**不要再提交真实密钥**
- 以下高危路径已被 `.gitignore` 排除，请勿手动 `git add -f`：`**/identity/**`、`*.pem`、`.run/`、`core/models/`、`scripts/bridge.env`、`config-local.py`
- 个人声线（`sounds/`）、个人照片素材（`视觉素材/`）不包含在本副本中，发布时也不要补回
