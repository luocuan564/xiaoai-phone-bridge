# 新电脑恢复流程

> 从零开始在新电脑上恢复 XiaoAI Phone Bridge 运行环境的完整指南。
>
> 代码、配置、音效资源都在 git 仓库里，但以下 3 类文件被 `.gitignore` 排除，需要单独处理：
> - **AI 模型文件**（约 582MB，太大不适合放 git）
> - **Python/Rust 依赖**（通过 `uv sync` 自动安装）
> - **OpenClaw 设备身份**（首次运行自动生成，但新身份需服务端重新授权）

---

## 1. 前置环境

### 1.1 安装 uv（Python 包管理器）

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
# 重启 shell 或 source 一下让 uv 进 PATH
source ~/.bashrc   # 或 ~/.zshrc
uv --version       # 确认安装成功
```

### 1.2 安装 Rust 工具链（编译原生扩展必需）

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
source ~/.cargo/env
rustc --version    # 确认安装成功
```

### 1.3 系统依赖（Linux）

Ubuntu/Debian 系统需要额外安装：

```bash
sudo apt update
sudo apt install -y pkg-config patchelf libasound2-dev portaudio19-dev
```

> - `pkg-config` / `patchelf`：maturin 编译 Rust 扩展需要
> - `libasound2-dev` / `portaudio19-dev`：`pyaudio` 音频采集需要

macOS 安装 Xcode Command Line Tools 即可：`xcode-select --install`

---

## 2. 克隆仓库

```bash
git clone git@github.com:<your-github-username>/xiaoai-phone-bridge.git
cd xiaoai-phone-bridge
```

> 将仓库地址替换为你自己的仓库，需要 GitHub SSH key 已配置好（`ssh -T git@github.com` 能通）。

---

## 3. 安装依赖

`uv sync` 会同时安装 Python 依赖并自动编译 Rust 原生扩展（`open_xiaoai_server`）：

```bash
uv sync
```

> **首次编译会比较慢**（需要下载 Rust crates 并编译 PyO3 扩展，约 3-10 分钟）。
> 编译成功后会在 `.venv/` 生成 `open_xiaoai_server` 模块。
>
> 如果修改了 `native/src/` 下的 Rust 代码，再次 `uv sync` 会自动重新编译（已配置 cache-keys）。

验证原生扩展编译成功：

```bash
uv run python -c "import open_xiaoai_server; print('✓ Rust 扩展加载成功')"
```

---

## 4. 下载 AI 模型文件

模型文件约 **582MB**，被 `.gitignore` 排除，需要手动下载。

### 4.1 下载

从原项目 release 下载模型压缩包：

```bash
# 下载模型压缩包（约 582MB）
wget https://github.com/coderzc/xiaoai-phone-bridge/releases/download/vad-kws-asr-models/models.tar.gz
# 国内如果慢，可以用代理或 ghproxy：
# wget https://ghproxy.com/https://github.com/coderzc/xiaoai-phone-bridge/releases/download/vad-kws-asr-models/models.tar.gz
```

### 4.2 解压到 core/models/

```bash
tar -xzf models.tar.gz -C core/models/
rm models.tar.gz
```

### 4.3 验证模型清单

解压后 `core/models/` 应包含以下文件：

```
core/models/
├── silero_vad.onnx                                          # VAD 模型
├── bpe.model                                                # KWS 相关
├── decoder.onnx                                             # KWS 相关
├── encoder.onnx                                             # KWS 相关
├── joiner.onnx                                              # KWS 相关
├── tokens.txt                                               # KWS 相关
├── sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/ # ASR (SenseVoice, 默认)
│   ├── model.int8.onnx
│   └── tokens.txt
└── sherpa-onnx-paraformer-trilingual-zh-cantonese-en/       # ASR (Paraformer, 可选)
    ├── am.mvn
    ├── model.int8.onnx
    └── tokens.txt
```

> `keywords.txt` 和 `exit_keywords.txt` 不需要手动下载，`scripts/start.sh` 启动时会自动生成。

### 4.4 按需精简

| 运行模式 | 需要的模型 |
|---------|-----------|
| 仅小爱（默认） | **不需要任何模型** |
| 小智 AI | VAD + KWS + ASR（全部） |
| OpenClaw + `local_asr` | VAD + KWS + ASR（全部） |
| OpenClaw + `xiaoai_asr` | VAD + KWS（不需要 ASR 模型目录） |

如果只用 `xiaoai_asr` 模式，可以删掉两个 `sherpa-onnx-*` ASR 目录省空间。

---

## 5. 配置

### 5.1 config.py（已在仓库里）

`config.py` 已经随仓库一起 clone 下来了，里面包含业务配置（OpenClaw session_key、TTS 音色等）。

**检查并按需修改**：

```bash
# 查看关键配置
grep -E "session_key|tts|asr|wake_words|exit_keywords" config.py
```

需要确认的配置项：
- **豆包 TTS**：`tts.doubao.app_id` 和 `access_key`（没配置也能跑，但豆包 TTS 不可用）
- **OpenClaw session_key**：已在 config.py 里，确认是否需要切换 agent
- **唤醒词**：`wake_words` 配置

### 5.2 OpenClaw 设备身份（自动生成）

OpenClaw 的设备身份（Ed25519 密钥）默认存储在 `~/.openclaw/identity/device.json`，被 `.gitignore` 排除。

**首次运行会自动生成新身份**，无需手动操作。但注意：

> ⚠️ **新电脑 = 新设备身份**
>
> 自动生成的是全新的 Ed25519 密钥对，OpenClaw 服务端会把它当作一个**新设备**。
> 如果服务端有设备白名单/授权机制，需要把新设备身份重新授权。
>
> 如果想**复用旧电脑的设备身份**，从旧电脑拷贝：
> ```bash
> # 在旧电脑上
> scp ~/.openclaw/identity/device.json 新电脑:~/.openclaw/identity/device.json
> ```

---

## 6. 启动

### 6.1 使用启动脚本（推荐）

```bash
# 按需设置环境变量
XIAOZHI_ENABLE=1 OPENCLAW_ENABLE=1 API_SERVER_ENABLE=1 ./scripts/start.sh
```

`start.sh` 会自动：
1. 检查 `uv` 已安装
2. 同步依赖
3. 检查模型文件（启用小智/OpenClaw 时）
4. 预生成 `keywords.txt` / `exit_keywords.txt`
5. 检查豆包 TTS 配置
6. 启动 `main.py`

### 6.2 直接启动

```bash
# 仅小爱模式（不需要模型）
uv run main.py

# 小智 + OpenClaw + API
XIAOZHI_ENABLE=1 OPENCLAW_ENABLE=1 API_SERVER_ENABLE=1 uv run main.py
```

### 6.3 环境变量速查

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `XIAOZHI_ENABLE` | 启用小智 AI | 禁用 |
| `OPENCLAW_ENABLE` | 启用 OpenClaw | 禁用 |
| `OPENAI_ENABLE` | 启用 OpenAI 兼容服务 | 禁用 |
| `API_SERVER_ENABLE` | 启用 HTTP API | 禁用 |
| `API_SERVER_PORT` | API 端口 | `9092` |
| `OPEN_XIAOAI_TOKEN` | Client 鉴权 token | 不鉴权 |
| `CONFIG_PATH` | 自定义配置文件 | `./config.py` |
| `LOGLEVEL` | 日志级别 | `INFO` |

---

## 7. 验证

启动后确认各服务正常：

```bash
# 1. 健康检查（如果启用了 API）
curl http://127.0.0.1:9092/api/health

# 2. 设备状态
curl http://127.0.0.1:9092/api/status

# 3. 看日志确认无报错
# 启动后等约 30s 加载模型，观察是否有 ERROR 日志
```

---

## 8. 常见问题

### Q: `uv sync` 编译 Rust 扩展失败？

**A:** 检查：
1. Rust 已安装：`rustc --version`
2. Linux 系统依赖已装：`sudo apt install pkg-config patchelf`
3. 看 `native/Cargo.toml` 依赖的 `open-xiaoai` git 仓库能否访问

### Q: 启动报 `ModuleNotFoundError: No module named 'open_xiaoai_server'`？

**A:** Rust 扩展没编译成功。重新跑 `uv sync`，或手动编译：
```bash
cd native && maturin develop --release && cd ..
```

### Q: KWS 初始化失败 / 找不到模型？

**A:** 模型文件没下载或路径不对。确认 `core/models/` 下有 `silero_vad.onnx` 等文件。仅小爱模式不需要模型，确认没误开 `XIAOZHI_ENABLE=1`。

### Q: OpenClaw 连接失败 / 设备未授权？

**A:** 新电脑生成了新设备身份。两个选择：
1. 从旧电脑拷贝 `~/.openclaw/identity/device.json` 复用身份
2. 在 OpenClaw 服务端授权新设备

### Q: 豆包 TTS 不可用？

**A:** `config.py` 里 `tts.doubao.app_id` / `access_key` 没配置。参考 [火山引擎文档](https://www.volcengine.com/docs/6561/1598757)申请。没配置也能跑，只是豆包 TTS 功能不可用。

### Q: 音箱连不上？

**A:** 本项目只是服务端，音箱上需要先装 Client 端：
- [刷机教程](https://github.com/idootop/open-xiaoai/blob/main/docs/flash.md)
- [Client 端安装](https://github.com/idootop/open-xiaoai/blob/main/packages/client-rust/README.md)

---

## 9. 快速恢复清单（TL;DR）

```bash
# 1. 装前置
curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.bashrc
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh && source ~/.cargo/env
sudo apt install -y pkg-config patchelf libasound2-dev portaudio19-dev

# 2. 克隆
git clone git@github.com:<your-github-username>/xiaoai-phone-bridge.git
cd xiaoai-phone-bridge

# 3. 装依赖（会自动编译 Rust 扩展）
uv sync

# 4. 下模型（启用小智/OpenClaw local_asr 才需要）
wget https://github.com/coderzc/xiaoai-phone-bridge/releases/download/vad-kws-asr-models/models.tar.gz
tar -xzf models.tar.gz -C core/models/ && rm models.tar.gz

# 5. 启动
XIAOZHI_ENABLE=1 OPENCLAW_ENABLE=1 API_SERVER_ENABLE=1 ./scripts/start.sh
```
