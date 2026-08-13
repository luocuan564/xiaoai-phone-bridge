import asyncio
import glob
import os
import random
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import requests

# 项目根目录（本 config.py 所在目录）
_PROJECT_ROOT = Path(__file__).resolve().parent


async def play_random_sound(speaker, agent, subdir):
    """从 sounds/{agent}/{subdir}/ 目录随机播放一个音频文件"""
    pattern = str(_PROJECT_ROOT / "sounds" / agent / subdir / "*.wav")
    files = sorted(glob.glob(pattern))
    print(f"[play_random_sound] agent={agent} subdir={subdir} files={len(files)}", flush=True)
    if files:
        chosen = random.choice(files)
        print(f"[play_random_sound] playing: {chosen}", flush=True)
        try:
            await speaker.play(server_file=chosen)
            print(f"[play_random_sound] done", flush=True)
            return True
        except Exception as e:
            print(f"[play_random_sound] ERROR: {e}", flush=True)
            return False
    return False


# 每次唤醒生成独立 Session，对话互不干扰
# 适合以下场景：
#   - "提问 → 回答"式交互，不需要 Agent 记住上下文
#   - 长期使用同一 Session 导致 Agent 上下文窗口堆积过长，影响响应质量和速度
# def new_session_key():
#     return f"agent:main:session-{uuid.uuid4().hex[:8]}"


async def before_wakeup(speaker, text, source, app):
    """
    处理收到的用户消息，并决定是否唤醒 AI。

    参数：
        speaker : SpeakerManager，可调用 play/abort_xiaoai/wake_up 等方法
        text    : 识别到的文字内容
        source  : 唤醒来源
                    'kws'    — 本地关键词唤醒（用户说了唤醒词）
                    'xiaoai' — 小爱同学收到用户语音指令
        app     : MainApp 实例，可调用 send_to_openclaw / send_to_openai 等方法

    返回值：
        "openclaw" — 进入 OpenClaw 连续对话流程
        "openai"   — 进入 OpenAI 兼容服务连续对话流程（例如 Hermes Agent API Server）
        "xiaozhi"  — 进入小智 AI 流程
        None       — 不做额外处理（可在此自行调用 app.send_to_openclaw 等）

    ---
    动态切换 session_key：
        每次进入此函数前，框架会自动将 session_key 重置为配置文件中的默认值。
        如需路由到其他 Agent，在 return "openclaw" 之前调用：
            app.set_openclaw_session_key("agent:main:xxx")
        不调用则自动使用 openclaw.session_key 的默认值，无需手动重置。
    """
    if source in ("kws", "phone_kws"):
        # Route to OpenClaw Agent by wake word
        if "小助手" in text:
            if not await play_random_sound(speaker, "lobster", "wake"):
                await speaker.play(text="小助手来了")
            return "openclaw"

        if "小秘书" in text:
            app.set_openclaw_session_key("agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>")
            if not await play_random_sound(speaker, "nekomono", "wake"):
                await speaker.play(text="小秘书来了")
            return "openclaw"

        if "小精灵" in text:
            await speaker.play(text="小精灵来了")
            return "openai"

        if "小智" in text:
            # v1：手机端不支持小智连续对话
            if source == "phone_kws":
                await speaker.play(text="请用音箱唤醒小智")
                return None
            await speaker.play(text="小智来了")
            return "xiaozhi"

        return None

    if source == "xiaoai":
        # --- 示例四：小爱指令按用户名路由到不同 Session ---
        # if text == "召唤小美":
        #     app.set_openclaw_session_key("agent:xiaomei:xiaoai-phone-bridge")
        #     await speaker.abort_xiaoai()
        #     return "openclaw"

        if text == "召唤小助手":
            await speaker.abort_xiaoai()
            return "openclaw"

        if text == "召唤小秘书":
            app.set_openclaw_session_key("agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>")
            await speaker.abort_xiaoai()
            return "openclaw"

        if text == "召唤小精灵":
            await speaker.abort_xiaoai()
            return "openai"  # OpenAI-compatible service continuous conversation

        if text == "召唤小智":
            await speaker.abort_xiaoai()
            return "xiaozhi"  # XiaoZhi AI

        if "让小助手" in text:
            await speaker.abort_xiaoai()
            # One-shot: send to OpenClaw and play the reply via TTS
            await app.send_to_openclaw_and_play_reply(text.replace("让小助手", ""))
            return None  # No further handling by the framework

        if "让小秘书" in text:
            app.set_openclaw_session_key("agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>")
            await speaker.abort_xiaoai()
            await app.send_to_openclaw_and_play_reply(text.replace("让小秘书", ""))
            return None

        if "告诉小助手" in text:
            await speaker.abort_xiaoai()
            # Fire-and-forget: let the Agent decide when/how to reply
            await app.send_to_openclaw(text.replace("告诉小助手", ""))
            return None

        if "告诉小秘书" in text:
            app.set_openclaw_session_key("agent:nekomomo:feishu:nekomomo:direct:ou_<your-feishu-open-id>")
            await speaker.abort_xiaoai()
            await app.send_to_openclaw(text.replace("告诉小秘书", ""))
            return None

        if "让小精灵" in text:
            await speaker.abort_xiaoai()
            await app.send_to_openai_and_play_reply(text.replace("让小精灵", ""))
            return None


async def after_wakeup(speaker, source=None, session_key=None):
    """
    退出唤醒状态

    - source: 退出来源
        - 'xiaozhi': 小智对话超时退出
        - 'openclaw': OpenClaw 连续对话退出
        - 'openai': OpenAI 兼容服务连续对话退出
    - session_key: 当前 OpenClaw/OpenAI 后端 session_key
        可据此区分是哪个 Agent 退出，例如播放不同的退出提示语
    """
    if source == "openclaw":
        agent_id = session_key.split(":")[1] if session_key else None
        agent_map = {
            "nekomomo": ("nekomono", "小秘书，再见"),
            "main": ("lobster", "小助手，再见"),
        }
        sound_dir, fallback_text = agent_map.get(agent_id, ("lobster", "再见"))
        if not await play_random_sound(speaker, sound_dir, "exit"):
            await speaker.play(text=fallback_text)
    if source == "openai":
        await speaker.play(text="小精灵，再见")
    if source == "xiaozhi":
        await speaker.play(text="小智，再见")

APP_CONFIG = {
    "wakeup": {
        # 自定义唤醒词列表（英文字母要全小写）
        "keywords": [
            "你好小智",
            "小智小智",
            "hi open claw",
            "你好小助手",
            "小助手你好",
            "你好小秘书",
            "小秘书你好",
            "小秘书小秘书",
            "小秘书",
            "你好小精灵",
            "小精灵你好",
        ],
        # 静音多久后自动退出唤醒（秒）
        "timeout": 45,
        # 语音识别结果回调
        "before_wakeup": before_wakeup,
        # 退出唤醒时的提示语（设置为空可关闭）
        "after_wakeup": after_wakeup,
    },
    "kws": {
        # 唤醒词置信度加成（越高越难误触发，越低越灵敏）
        "keywords_score": 2.0,
        # 唤醒词检测阈值（越低越灵敏，越高越难触发）
        "keywords_threshold": 0.2,
        # 唤醒词检测时的最小静默时长（ms），静默超过该时长则判定为说完
        "min_silence_duration": 480,
        # KWS 门控用 VAD 阈值（可低于对话端点阈值，避免漏喂关键词）
        "vad_threshold": 0.15,
    },
    "vad": {
        # 语音检测阈值（0-1，越小越灵敏）。0.05 极易把底噪当语音，推荐 0.3~0.5
        "threshold": 0.35,
        # 最小「真实语音」时长（ms，不含前后静音填充）
        "min_speech_duration": 400,
        # 连续语音 onset（ms），不足则视为噪声毛刺
        "min_speech_onset_ms": 96,
        # 最小静默时长（ms）
        "min_silence_duration": 1200,
    },
    "audio_input": {
        # Input gain multiplier before VAD/KWS/ASR. Use 1.0 to disable.
        "gain": 1.5,
    },
    "asr": {
        # 支持:
        #   本地: "sense_voice"（默认）、"paraformer"、"fire_red_asr"
        #   云端: "doubao"（录音文件 AUC）、"doubao_stream"（流式 SAUC 2.0）
        # 生产当前：豆包流式 2.0；切回本地改为 "sense_voice" 即可
        "model": "doubao_stream",
        # SenseVoice 语种：zh 可显著减少 the/yaeh 类英文噪声幻觉；多语场景可改 auto
        "language": "zh",
        # 是否优先使用 INT8 量化模型（仅本地模型生效）
        "int8": True,
        # 过短音频不送 ASR（ms）
        "min_audio_ms": 300,
        # 过滤纯英文短噪声幻觉（中文场景建议 True）
        "require_cjk": True,
        # 无汉字时允许的最大拉丁字母/数字长度，超过则当作正常英文句保留
        "max_non_cjk_chars": 8,
        # 有效字符下限（汉字/字母/数字）
        "min_chars": 1,
        # 可选：显式指定 core/models/ 下的模型目录名（仅本地模型生效）
        # "model_dir": "",
        "doubao": {
            # 录音文件识别（AUC）—— 与流式 SAUC 资源不可混用
            # "standard": 录音文件识别标准版，调用 /submit + /query
            # "flash": 录音文件极速版，调用 /recognize/flash
            "mode": "flash",
            "app_key": "",      # 火山引擎 App Key（留空则不启用豆包 ASR）
            "access_key": "",   # 火山引擎 Access Key（留空则不启用豆包 ASR）
            "resource_id": "volc.bigasr.auc_turbo",
            "language": "",
            "submit_timeout": 10,
            "query_timeout": 10,
            "poll_interval": 0.5,
            "max_wait_seconds": 20,
        },
        # 流式语音识别 2.0（SAUC WebSocket）
        # 使用时将 asr.model 设为 "doubao_stream"
        # 文档: https://www.volcengine.com/docs/6561/1354869
        "doubao_stream": {
            "app_key": "",      # 火山引擎 App Key（留空则不启用流式 ASR）
            "access_key": "",   # 火山引擎 Access Key（留空则不启用流式 ASR）
            # 流式 2.0 小时版；并发版用 volc.seedasr.sauc.concurrent
            "resource_id": "volc.seedasr.sauc.duration",
            # nostream: 整段推流后出 final（方案 A 推荐）；
            # 也可改为 bigmodel / bigmodel_async（真·边说边推需方案 B）
            "ws_url": "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream",
            "model_name": "bigmodel",
            "segment_duration_ms": 200,
            "send_interval_ms": 0,
            "connect_timeout": 15,
            "request_timeout": 30,
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": False,
            "show_utterances": False,
            "result_type": "full",
            # 仅 bigmodel_nostream 支持；空=默认多方言
            "language": "",
            "uid": "xiaoai-phone-bridge",
        },
    },
    "xiaozhi": {
        "OTA_URL": "http://127.0.0.1:8003/xiaozhi/ota/",
        "WEBSOCKET_URL": "ws://127.0.0.1:8000/xiaozhi/v1/",
        "WEBSOCKET_ACCESS_TOKEN": "", #（可选）一般用不到这个值
        "DEVICE_ID": "aa:bb:cc:dd:ee:ff", #（可选）默认自动生成
        "VERIFICATION_CODE": "", # 首次登陆时，验证码会在这里更新
    },
    "xiaoai": {
        "continuous_conversation_mode": True,
        "exit_command_keywords": ["停止", "退下", "退出", "下去吧"],
        "max_listening_retries": 2,  # 最多连续重新唤醒次数
        "exit_prompt": "再见，主人",
        "continuous_conversation_keywords": ["开启连续对话", "启动连续对话", "我想跟你聊天"]
    },
    # TTS (Text-to-Speech) Configuration
    "tts": {
        "doubao": {
            # 豆包语音合成 API 配置
            # 文档地址: https://www.volcengine.com/docs/6561/1598757?lang=zh
            # 产品地址: https://www.volcengine.com/docs/6561/1871062
            "app_id": "",         # 火山引擎 App ID（留空则不启用豆包 TTS）
            "access_key": "",     # 火山引擎 Access Key（留空则不启用豆包 TTS）
            # 2.0 官方音色（自动 resource_id=seed-tts-2.0）；声音复刻填 S_xxx + resource_id seed-icl-2.0
            "default_speaker": "zh_female_vv_uranus_bigtts",
            # 可选强制 resource：seed-tts-2.0 / seed-icl-2.0 / seed-tts-1.0；空则按 speaker 自动检测
            # "resource_id": "seed-tts-2.0",
            "audio_format": "pcm",  # 推荐默认值：局域网稳定环境下首音更快、播放更顺
            "stream": True,  # 推荐默认值：边合成边播放，首音延迟更低
            # 2.0 情感/风格指令（context_texts，仅首条生效；与 nekomomo-tts --context-texts 同语义）
            "context_texts": [
                "用自然亲切、有感情的声线说话，语气生动",
            ],
            # 1.0 多情感音色可用 emotion 枚举，如 happy/sad/angry；2.0 优先用 context_texts
            # "emotion": None,
        }
    },
    # OpenClaw Configuration
    "openclaw": {
        "url": "ws://127.0.0.1:18789",  # OpenClaw WebSocket 地址 (host network mode)
        "token": "",  # OpenClaw 认证令牌
        # 输入模式：
        #   - "local_asr": VAD + ASRService（sense_voice / doubao_stream 等）
        #   - "xiaoai_asr": 实验链路，唤醒小爱后接管原生 ASR 结果给 OpenClaw
        # 使用 doubao_stream 时必须为 local_asr（xiaoai_asr 不走 ASRService）
        "input_mode": "local_asr",
        # session_key 格式：agent:<agentId>:<rest>
        #   agentId: OpenClaw 中配置的 Agent ID（默认为 main）
        #   rest:    会话标识，可自由命名，用于区分不同来源/场景 （默认为 xiaoai-phone-bridge)
        # 也可在运行时动态切换（下一条消息即刻生效，无需重连）：
        #   app.set_openclaw_session_key("agent:assistant:xiaoai-phone-bridge")
        "session_key": "agent:main:xiaoai-phone-bridge",
        # 设备身份文件（已迁入本仓库 openclaw/identity/；该目录 gitignore，勿提交私钥）
        "identity_path": str(_PROJECT_ROOT / "openclaw" / "identity" / "device.json"),
        "tts_speed": 1.0,  # TTS 语速 (0.5-2.0)，仅豆包 TTS 生效，小爱原生 TTS 不支持调速
        # TTS：豆包音色 ID / "xiaoai" 小爱原生 / "custom_script" 外部脚本
        # 不设置则用 tts.doubao.default_speaker（当前为 2.0 音色）
        "tts_speaker": "zh_female_vv_uranus_bigtts",
        # 默认情感指令（可被 agent_tts_contexts / tts.doubao.context_texts 覆盖）
        "tts_context_texts": [
            "用自然亲切、有感情的声线说话，语气生动",
        ],
        # "tts_emotion": "happy",  # 仅 1.0 多情感音色
        # 可按 agentId 单独覆盖音色，优先级高于 tts_speaker
        # agentId 来自 session_key，格式为：agent:<agentId>:<rest>
        # 小秘书：与小助手同一条内置流式 Doubao 链路，仅音色改为克隆声线 S_<your-clone-voice-id>
        # （不再走 custom_script 整段合成，降低首字延迟）
        "agent_tts_speakers": {
            "nekomomo": "S_<your-clone-voice-id>",
        },
        # 按 agent 指定 resource_id（克隆 2.0 必须 seed-icl-2.0）
        "agent_tts_resource_ids": {
            "nekomomo": "seed-icl-2.0",
        },
        # 按 agent 覆盖 context_texts（2.0 情感指令）
        "agent_tts_contexts": {
            "main": ["用自然亲切、有感情的声线说话，语气生动"],
            "nekomomo": ["用温柔慵懒的声线，像刚睡醒一样"],
        },
        # "agent_tts_emotions": {"assistant": "happy"},
        # 备用：若需回退到整段 WS 合成（首包更慢），可再把 agent_tts_speakers.nekomomo 设为 custom_script
        "agent_custom_tts_commands": {
            # 示例：自定义整段 TTS 合成命令（按需填写自己的客户端路径、App ID 与密钥）
            "nekomomo": "",
        },
        "response_timeout": 120,  # 等待 OpenClaw agent 响应的超时时间（秒）
        "exit_keywords": ["退出", "停止", "再见"],  # 退出连续对话的关键词
        # rule_prompt: 用于「自动播放」和「连续对话」场景
        #   - send_to_openclaw_and_play_reply() 会自动追加
        #   - OpenClawConversationController 会自动追加
        "rule_prompt": "注意：当前为小爱音响呼入，回复内容会自动转语音，直接回复即可",
        # rule_prompt_for_skill: 用于「Agent 自主播报」场景（方式三）
        #   - send_to_openclaw() 会自动追加
        #   - 告诉 Agent 需要调用 xiaoai-tts skill 来播报，因为服务端不会自动播放
        "rule_prompt_for_skill": "注意：这条消息是主人通过小爱音箱发送的，他看不到你回复的文字，调用 `xiaoai-tts` skill 播报出来。字数控制在300字以内"
    },
    # 多音箱展示名（方案 B 瘦身：多 client 同时在线，手机 WebUI 点选播放目标）
    # id: 逻辑名（手机 UI / 协议用）；sn: 音箱 micocfg_sn（native 注册主键）
    "speakers": [
        {"id": "living", "name": "客厅", "sn": "SN_PLACEHOLDER_1"},   # 01247
        {"id": "bedroom", "name": "卧室", "sn": "SN_PLACEHOLDER_2"},  # 80860
    ],
    # 手机 Web 输入（Android Chrome HTTPS + WSS）
    # 环境变量 PHONE_ENABLE=1 开启；详见 docs/design-phone-web-ui.md
    "phone": {
        "enable": False,
        "host": "0.0.0.0",
        "port": 8767,  # 单端口 HTTPS + WSS /ws
        "tls_cert": "",  # 空则自动生成自签证书到 ~/.cache/xiaoai-phone-bridge/phone-tls/
        "tls_key": "",
        "sample_rate": 16000,
        "path_ws": "/ws",
        "max_sessions": 1,
        "auth_token": "",  # 非空时 hello 必须带相同 token
        # 开麦后丢弃音频的保护窗（ms），抑制 AGC/底噪导致的空识别
        "uplink_settle_ms": 150,
        # UI 按钮文案 only；v1 不写入 exit_keywords.txt
        "interrupt_keywords": ["打断", "停下"],
        "exit_sound_on_disconnect": True,
        # "exit_keywords_score": 2.0,
        # "exit_keywords_threshold": 0.2,
    },
    # OpenAI-compatible Service Configuration
    # 可接入 Hermes Agent API Server、OpenAI、Ollama、LM Studio 等兼容 /v1/chat/completions 的服务
    "openai": {
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        # 输入模式：
        #   - "local_asr": 使用本地 VAD + SherpaASR
        #   - "xiaoai_asr": 接管小爱原生 ASR 结果
        "input_mode": "local_asr",
        "session_key": "default",
        "system_prompt": "",
        "temperature": 0.7,
        "max_tokens": 512,
        "history_max_messages": 20,
        "response_timeout": 120,
        "tts_speed": 1.0,
        "tts_speaker": "xiaoai",
        "session_tts_speakers": {},
        "exit_keywords": ["退出", "停止", "再见"],
        "rule_prompt": "注意：将结果处理成纯文字版，不要返回任何 markdown 格式，也不要包含任何代码块，并将字数控制在300字以内",
        "rule_prompt_for_skill": "注意：这条消息是主人通过小爱音箱发送的，他看不到你回复的文字。字数控制在300字以内",
        "extra_body": {},
    },
}
