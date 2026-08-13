# 手机 Web 语音输入

Android Chrome 打开桥接 HTTPS 页面，用手机麦克风完成「唤醒 → 对话 → 再见」，**提示音与 TTS 在小爱音箱播放**。

- **交付 / 运维（启动、维护、故障速查）**：[`PHONE_DELIVERY.md`](./PHONE_DELIVERY.md)  
- 设计文档：[`design-phone-web-ui.md`](./design-phone-web-ui.md)

## 启动

```bash
# 推荐：OpenClaw + 手机 + API（可选）
OPENCLAW_ENABLE=1 PHONE_ENABLE=1 API_SERVER_ENABLE=1 uv run main.py

# 仅手机 + OpenClaw，关闭音箱麦（可选）
OPENCLAW_ENABLE=1 PHONE_ENABLE=1 AUDIO_INPUT_ENABLE=0 uv run main.py
```

手机浏览器访问（把 IP 换成桥接主机局域网地址）：

```text
https://192.168.x.x:8767/
```

### 首次信任证书（必做，否则装不出无导航栏的 PWA）

桥接用的是自签证书，**必须是 `CA:TRUE` 的 CA 证书**，手机才能安装为信任锚（旧版生成的叶子证书无法信任，地址栏会一直红叉、PWA 也只会以浏览器形态打开）。证书生成在 `~/.cache/xiaoai-phone-bridge/phone-tls/`（SAN 自动含本机局域网 IP）。

Android 安装步骤：

1. 浏览器打开 `https://192.168.x.x:8767/ca.crt`，下载证书文件（或页面内「主题 → 安装证书」入口直接下载）
2. 系统 设置 → 安全 → 更多安全设置 → 加密与凭据 → 安装证书 → **CA 证书** → 选择下载的文件（需锁屏密码/指纹）
3. 重启 Edge，再打开页面：地址栏锁图标应无红叉（页面内「安装证书」入口也会消失）
4. 菜单 ⋯ → **「安装应用」**（不要选「添加到手机」——那只是带浏览器栏的快捷方式），或页面内「安装为应用」
5. 若之前装过快捷方式，先卸载再装

> 证书升级（`CA:TRUE` 改动）会在桥接重启时自动检测重签，无需手动删旧证书；也可用 `PHONE_TLS_FORCE_REGEN=1` 强制重签。

> 显示模式固定为 `standalone`：保留顶部通知栏（颜色跟随 `theme_color`，与 App 背景一致）。不要用 `fullscreen`——Edge Android 的 fullscreen 会隐藏通知栏且顶部留一条纯黑，观感割裂。

> **已知限制**：Edge Android（及部分 Chromium 版本）在 Android 15+ 上存在已知 bug——安装版 PWA 的状态栏不应用 `theme_color`，浅色模式下显示系统默认白色条。属浏览器行为（WebView 内容无法绘制到状态栏区域），上游 Chromium 修复中；可用 Chrome 安装对比（Chrome WebAPK 会正确着色），或待 Edge 更新。

点「开启麦克风」后说唤醒词。

## 两层状态

| 层 | 行为 |
|----|------|
| Layer1 IDLE | 只识别唤醒词（你好小助手 / 小秘书…） |
| Layer2 CONV | 只识别退出词（再见/退出/停止）+ VAD→ASR→Agent→音箱 TTS |

TTS 播放期间手机上行硬静音；打断仅 UI 按钮。

## 配置

`config.py` → `phone` 段；`before_wakeup` 已支持 `source == "phone_kws"`。

关键词生成：`PHONE_ENABLE=1` 时 `keywords.py` 会写 `keywords.txt` + `exit_keywords.txt`。

## 状态 API

`GET /api/status` → `data.phone`：`{connected, state, layer, backend, muted}`
