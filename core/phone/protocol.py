"""手机 WebSocket 协议常量与消息类型。"""

from enum import Enum


class LayerMode(str, Enum):
    """服务端 KWS 层：wake=仅唤醒词，exit=仅退出词。"""

    WAKE = "wake"
    EXIT = "exit"


class PhoneState(str, Enum):
    """服务端会话状态（客户端 UI 镜像）。"""

    IDLE = "idle"
    WAIT_SPEAKER = "wait_speaker"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    EXITING = "exiting"


# 客户端 → 服务端（JSON 文本帧）
MSG_HELLO = "hello"
MSG_BYE = "bye"
MSG_INTERRUPT = "interrupt"
MSG_PING = "ping"
MSG_SET_TARGET_SPEAKER = "set_target_speaker"
MSG_LIST_SPEAKERS = "list_speakers"

# 服务端 → 客户端
MSG_HELLO_ACK = "hello_ack"
MSG_STATE = "state"
MSG_KWS_DETECT = "kws_detect"
MSG_ASR_FINAL = "asr_final"
MSG_AGENT_REPLY = "agent_reply"  # OpenClaw/OpenAI 回复全文（TTS 前下发）
MSG_TTS_START = "tts_start"
MSG_TTS_END = "tts_end"
MSG_ERROR = "error"
MSG_PONG = "pong"
MSG_SPEAKERS = "speakers"

# 二进制帧：PCM s16le mono 16 kHz
DEFAULT_SAMPLE_RATE = 16000
SILERO_FRAME_SAMPLES = 512
SILERO_FRAME_BYTES = SILERO_FRAME_SAMPLES * 2  # int16

ERROR_BUSY = "busy"
ERROR_AUTH = "auth"
ERROR_BAD_RATE = "bad_rate"
ERROR_PROTOCOL = "protocol"
