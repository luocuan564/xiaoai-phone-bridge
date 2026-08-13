#!/bin/bash
# nekomomo TTS → XiaoAI Speaker Bridge
# 用法: ./nekomomo-tts-play.sh "要说的话"
#       ./nekomomo-tts-play.sh --context "用温柔慵懒的声音撒娇" "要说的话"

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# 改为你自己的 TTS CLI 路径（如 /path/to/tts-cli.js）
TTS_CLI="<openclaw-workspace>/skills/nekomomo-tts/tts-cli.js"
# 改为音箱侧 Bridge 服务地址
BRIDGE_API="http://127.0.0.1:9092"
TMP_DIR="/tmp/nekomomo-xiaoai"

CONTEXT=""
TEXT=""

# 解析参数
while [[ $# -gt 0 ]]; do
    case "$1" in
        --context)
            CONTEXT="$2"
            shift 2
            ;;
        *)
            TEXT="$1"
            shift
            ;;
    esac
done

if [ -z "$TEXT" ]; then
    echo "用法: $0 [--context '情感提示'] '要说的话'" >&2
    exit 1
fi

mkdir -p "$TMP_DIR"

OGG_OUT="$TMP_DIR/tts_output.ogg"
WAV_OUT="$TMP_DIR/tts_output.wav"

echo "🎤 nekomomo TTS: $TEXT"

# 调用 nekomomo 原版 TTS
CTX_ARG=()
if [ -n "$CONTEXT" ]; then
    CTX_ARG=(--context-texts "$CONTEXT")
fi

node "$TTS_CLI" --text "$TEXT" "${CTX_ARG[@]}" --output "$OGG_OUT" --format ogg 2>/dev/null

# 转成 WAV（音箱播放需要）
ffmpeg -y -i "$OGG_OUT" -ar 24000 -ac 1 -sample_fmt s16 "$WAV_OUT" 2>/dev/null

echo "📤 推送到音箱..."

# 通过 Bridge API 播放
curl -s -X POST "$BRIDGE_API/api/play/file" \
    -F "file=@$WAV_OUT" > /dev/null

echo "✅ 播放完成"
