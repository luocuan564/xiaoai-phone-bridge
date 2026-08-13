#!/usr/bin/env bash
#
# XiaoAI Phone Bridge 一键管理脚本
#
# 用法:
#   ./scripts/bridge.sh start|stop|restart|status|logs|run|env|help
#   ./scripts/bridge.sh status -v          # 更详细
#   ./scripts/bridge.sh logs -f            # 跟踪日志
#   ./scripts/bridge.sh start --sync       # 启动前 uv sync + 模型检查
#
# 环境文件（可选）:
#   scripts/bridge.env  — 复制自 bridge.env.example
#   也可在命令前临时覆盖: PHONE_ENABLE=0 ./scripts/bridge.sh start
#

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

RUNTIME_DIR="${BRIDGE_RUNTIME_DIR:-$ROOT/.run}"
PID_FILE="$RUNTIME_DIR/bridge.pid"
LOG_FILE="${BRIDGE_LOG_FILE:-$RUNTIME_DIR/bridge.log}"
LAUNCH_ENV_FILE="$RUNTIME_DIR/launch.env"
ENV_FILE="${BRIDGE_ENV_FILE:-$ROOT/scripts/bridge.env}"
EXAMPLE_ENV="$ROOT/scripts/bridge.env.example"

# ---------- colors ----------
if [[ -t 1 ]]; then
  RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[1;33m'
  BLUE=$'\033[0;34m'; CYAN=$'\033[0;36m'; BOLD=$'\033[1m'
  DIM=$'\033[2m'; NC=$'\033[0m'
else
  RED=; GREEN=; YELLOW=; BLUE=; CYAN=; BOLD=; DIM=; NC=
fi

ok()   { printf '%s✓%s %s\n' "$GREEN" "$NC" "$*"; }
warn() { printf '%s⚠%s %s\n' "$YELLOW" "$NC" "$*"; }
err()  { printf '%s✗%s %s\n' "$RED" "$NC" "$*" >&2; }
info() { printf '%s•%s %s\n' "$CYAN" "$NC" "$*"; }
hdr()  { printf '\n%s%s%s\n' "$BOLD" "$*" "$NC"; }
kv()   { printf '  %-22s %s\n' "$1" "$2"; }

truthy() {
  local v
  v=$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')
  [[ "$v" =~ ^(1|true|yes|on)$ ]]
}

flag_label() {
  if truthy "${1:-}"; then
    printf '%sON %s' "$GREEN" "$NC"
  else
    printf '%sOFF%s' "$DIM" "$NC"
  fi
}

# ---------- env load ----------
load_env_file() {
  if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
  fi
}

# 启动默认：贴近交付常用组合；bridge.env / 命令行可覆盖
apply_start_defaults() {
  : "${OPENCLAW_ENABLE:=1}"
  : "${PHONE_ENABLE:=1}"
  : "${API_SERVER_ENABLE:=1}"
  : "${XIAOZHI_ENABLE:=0}"
  : "${OPENAI_ENABLE:=0}"
  : "${AUDIO_INPUT_ENABLE:=1}"
  : "${API_SERVER_HOST:=0.0.0.0}"
  : "${API_SERVER_PORT:=9092}"
}

# 状态展示回落：与 main.py 未设置时的语义一致（功能默认关，音箱麦默认开）
apply_status_fallbacks() {
  : "${OPENCLAW_ENABLE:=0}"
  : "${PHONE_ENABLE:=0}"
  : "${API_SERVER_ENABLE:=0}"
  : "${XIAOZHI_ENABLE:=0}"
  : "${OPENAI_ENABLE:=0}"
  : "${AUDIO_INPUT_ENABLE:=1}"
  : "${API_SERVER_HOST:=127.0.0.1}"
  : "${API_SERVER_PORT:=9092}"
}

save_launch_env() {
  mkdir -p "$RUNTIME_DIR"
  cat >"$LAUNCH_ENV_FILE" <<EOF
# saved at $(date '+%Y-%m-%d %H:%M:%S')
OPENCLAW_ENABLE=${OPENCLAW_ENABLE:-}
PHONE_ENABLE=${PHONE_ENABLE:-}
API_SERVER_ENABLE=${API_SERVER_ENABLE:-}
XIAOZHI_ENABLE=${XIAOZHI_ENABLE:-}
OPENAI_ENABLE=${OPENAI_ENABLE:-}
AUDIO_INPUT_ENABLE=${AUDIO_INPUT_ENABLE:-}
API_SERVER_HOST=${API_SERVER_HOST:-}
API_SERVER_PORT=${API_SERVER_PORT:-}
PHONE_HOST=${PHONE_HOST:-}
PHONE_PORT=${PHONE_PORT:-}
OPEN_XIAOAI_TOKEN=${OPEN_XIAOAI_TOKEN:+***}
CONFIG_PATH=${CONFIG_PATH:-}
EOF
}

export_runtime_env() {
  export OPENCLAW_ENABLE PHONE_ENABLE API_SERVER_ENABLE
  export XIAOZHI_ENABLE OPENAI_ENABLE AUDIO_INPUT_ENABLE
  export API_SERVER_HOST API_SERVER_PORT
  [[ -n "${PHONE_HOST:-}" ]] && export PHONE_HOST
  [[ -n "${PHONE_PORT:-}" ]] && export PHONE_PORT
  [[ -n "${OPEN_XIAOAI_TOKEN:-}" ]] && export OPEN_XIAOAI_TOKEN
  [[ -n "${CONFIG_PATH:-}" ]] && export CONFIG_PATH
  [[ -n "${OPENCLAW_DEVICE_IDENTITY_PATH:-}" ]] && export OPENCLAW_DEVICE_IDENTITY_PATH

  # onnxruntime for sherpa
  local onnx_capi=""
  if [[ -d "$ROOT/.venv" ]]; then
    onnx_capi=$(find "$ROOT/.venv" -path "*/onnxruntime/capi" -type d 2>/dev/null | head -1 || true)
  fi
  if [[ -n "$onnx_capi" ]]; then
    export LD_LIBRARY_PATH="${onnx_capi}:${ROOT}/.venv/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    if [[ "$(uname -s)" == "Darwin" ]]; then
      export DYLD_LIBRARY_PATH="${onnx_capi}${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
    fi
  fi
}

# ---------- process ----------
is_pid_alive() {
  local pid="${1:-}"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

read_pid() {
  if [[ -f "$PID_FILE" ]]; then
    tr -d ' \n' <"$PID_FILE" || true
  fi
}

# 避免 pgrep -f main.py 误伤：优先 PID 文件，其次 cwd=ROOT 的 python main.py
find_bridge_pids() {
  local pid
  pid=$(read_pid)
  if is_pid_alive "$pid"; then
    echo "$pid"
    return 0
  fi
  # 扫描：cmdline 以 main.py 结尾，且 cwd 为本项目
  local p cmd cwd
  for p in /proc/[0-9]*; do
    [[ -r "$p/cmdline" ]] || continue
    cmd=$(tr '\0' ' ' <"$p/cmdline" 2>/dev/null || true)
    [[ "$cmd" == *"main.py"* ]] || continue
    # 排除编辑器 / 本脚本 grep
    [[ "$cmd" == *bridge.sh* ]] && continue
    cwd=$(readlink -f "$p/cwd" 2>/dev/null || true)
    if [[ "$cwd" == "$ROOT" ]]; then
      basename "$p"
    fi
  done
}

process_running() {
  local pids
  pids=$(find_bridge_pids | head -1 || true)
  [[ -n "$pids" ]]
}

resolve_python() {
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    echo "$ROOT/.venv/bin/python"
  elif command -v uv >/dev/null 2>&1; then
    echo "uv run python"
  else
    echo "python3"
  fi
}

cmd_preflight() {
  local do_sync="${1:-0}"
  if [[ ! -f "$ROOT/main.py" ]]; then
    err "未找到 main.py，ROOT=$ROOT"
    exit 1
  fi
  if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    if command -v uv >/dev/null 2>&1; then
      warn "未找到 .venv，尝试 uv sync..."
      do_sync=1
    else
      err "未找到 .venv/bin/python，请先: uv sync"
      exit 1
    fi
  fi
  if [[ "$do_sync" == "1" ]]; then
    if command -v uv >/dev/null 2>&1; then
      info "uv sync..."
      CMAKE_POLICY_VERSION_MINIMUM=3.5 uv sync
      ok "依赖已同步"
    else
      err "需要 uv 才能 --sync"
      exit 1
    fi
  fi

  # 需要模型时检查（与 start.sh 类似，轻量）
  if truthy "${XIAOZHI_ENABLE:-}" || truthy "${OPENCLAW_ENABLE:-}" || truthy "${OPENAI_ENABLE:-}" || truthy "${PHONE_ENABLE:-}"; then
    local model_dir="$ROOT/core/models"
    local missing=0
    for f in silero_vad.onnx encoder.onnx decoder.onnx joiner.onnx tokens.txt; do
      if [[ ! -f "$model_dir/$f" ]]; then
        warn "缺少模型: core/models/$f"
        missing=1
      fi
    done
    if [[ "$missing" -eq 1 ]]; then
      warn "模型不齐时可运行: ./scripts/start.sh（会自动下载）或手动补齐 core/models/"
    fi
  fi
}

cmd_start() {
  local do_sync=0
  local foreground=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --sync) do_sync=1; shift ;;
      --fg|fg) foreground=1; shift ;;
      *) shift ;;
    esac
  done

  load_env_file
  apply_start_defaults
  export_runtime_env
  cmd_preflight "$do_sync"

  local existing
  existing=$(find_bridge_pids | head -1 || true)
  if [[ -n "$existing" ]]; then
    warn "已在运行 (PID $existing)。如需重启: $0 restart"
    cmd_status
    return 0
  fi

  mkdir -p "$RUNTIME_DIR"
  save_launch_env

  local py
  py=$(resolve_python)

  hdr "启动 XiaoAI Phone Bridge"
  kv "项目目录" "$ROOT"
  kv "Python" "$py"
  kv "日志" "$LOG_FILE"
  echo ""
  info "模块开关:"
  kv "OpenClaw" "$(flag_label "$OPENCLAW_ENABLE")"
  kv "Phone Web" "$(flag_label "$PHONE_ENABLE")"
  kv "API Server" "$(flag_label "$API_SERVER_ENABLE")"
  kv "小智 AI" "$(flag_label "$XIAOZHI_ENABLE")"
  kv "OpenAI" "$(flag_label "$OPENAI_ENABLE")"
  kv "音箱麦输入" "$(flag_label "$AUDIO_INPUT_ENABLE")"
  kv "API 监听" "${API_SERVER_HOST}:${API_SERVER_PORT}"
  echo ""

  if [[ "$foreground" == "1" ]]; then
    info "前台运行 (Ctrl+C 退出)..."
    # shellcheck disable=SC2086
    exec $py main.py
  fi

  # 后台
  # shellcheck disable=SC2086
  nohup $py main.py >>"$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" >"$PID_FILE"
  sleep 0.8
  if is_pid_alive "$pid"; then
    ok "已启动 PID=$pid"
    info "查看日志: $0 logs -f"
    info "查看状态: $0 status"
  else
    err "进程启动后退出，请检查日志: $LOG_FILE"
    tail -n 40 "$LOG_FILE" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
  fi
}

cmd_stop() {
  local pids
  pids=$(find_bridge_pids || true)
  if [[ -z "${pids//[$'\n']/}" ]]; then
    warn "未在运行"
    rm -f "$PID_FILE"
    return 0
  fi

  hdr "停止 XiaoAI Phone Bridge"
  local pid
  for pid in $pids; do
    info "发送 SIGTERM → PID $pid"
    kill "$pid" 2>/dev/null || true
  done

  local i
  for i in $(seq 1 20); do
    pids=$(find_bridge_pids || true)
    [[ -z "${pids//[$'\n']/}" ]] && break
    sleep 0.25
  done

  pids=$(find_bridge_pids || true)
  if [[ -n "${pids//[$'\n']/}" ]]; then
    for pid in $pids; do
      warn "强制 SIGKILL → PID $pid"
      kill -9 "$pid" 2>/dev/null || true
    done
    sleep 0.2
  fi

  rm -f "$PID_FILE"
  ok "已停止"
}

cmd_restart() {
  local args=("$@")
  cmd_stop || true
  sleep 0.5
  cmd_start "${args[@]}"
}

cmd_logs() {
  local follow=0
  local lines=80
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--follow) follow=1; shift ;;
      -n) lines="${2:-80}"; shift 2 ;;
      -n*) lines="${1#-n}"; shift ;;
      *) shift ;;
    esac
  done
  if [[ ! -f "$LOG_FILE" ]]; then
    warn "日志不存在: $LOG_FILE"
    return 1
  fi
  if [[ "$follow" == "1" ]]; then
    tail -n "$lines" -f "$LOG_FILE"
  else
    tail -n "$lines" "$LOG_FILE"
  fi
}

# ---------- status helpers ----------
port_listen_info() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -tlnH "sport = :$port" 2>/dev/null | head -1 || true
  elif command -v netstat >/dev/null 2>&1; then
    netstat -tln 2>/dev/null | grep -E "[:.]$port " | head -1 || true
  fi
}

port_status_line() {
  local name="$1" port="$2" note="$3"
  local line
  line=$(port_listen_info "$port")
  if [[ -n "$line" ]]; then
    printf '  %-18s %sLISTEN%s  :%-5s  %s\n' "$name" "$GREEN" "$NC" "$port" "$note"
  else
    printf '  %-18s %s----%s    :%-5s  %s\n' "$name" "$DIM" "$NC" "$port" "$note"
  fi
}

http_probe() {
  local url="$1"
  if ! command -v curl >/dev/null 2>&1; then
    echo "curl 不可用"
    return
  fi
  local code body
  code=$(curl -sS -o /tmp/bridge-probe-body.$$ -w '%{http_code}' --connect-timeout 2 --max-time 3 "$url" 2>/dev/null || echo "000")
  body=$(head -c 400 /tmp/bridge-probe-body.$$ 2>/dev/null || true)
  rm -f /tmp/bridge-probe-body.$$
  echo "$code|$body"
}

# 从运行中进程 /proc/PID/environ 读取真实开关（最准确）
load_env_from_pid() {
  local pid="$1"
  local environ="/proc/$pid/environ"
  [[ -r "$environ" ]] || return 1
  local line key val
  while IFS= read -r -d '' line; do
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      OPENCLAW_ENABLE|OPENCLAW_ENABLED|PHONE_ENABLE|API_SERVER_ENABLE|\
      XIAOZHI_ENABLE|OPENAI_ENABLE|AUDIO_INPUT_ENABLE|\
      API_SERVER_HOST|API_SERVER_PORT|PHONE_HOST|PHONE_PORT|CONFIG_PATH)
        printf -v "$key" '%s' "$val"
        ;;
    esac
  done <"$environ"
  # 兼容旧变量
  if [[ -z "${OPENCLAW_ENABLE:-}" && -n "${OPENCLAW_ENABLED:-}" ]]; then
    OPENCLAW_ENABLE="$OPENCLAW_ENABLED"
  fi
  return 0
}

load_saved_or_current_env() {
  ENV_SOURCE="默认/当前 shell"
  local pid
  pid=$(find_bridge_pids | head -1 || true)
  if [[ -n "$pid" ]] && load_env_from_pid "$pid"; then
    ENV_SOURCE="运行中进程 PID=$pid (/proc environ)"
    apply_status_fallbacks
  elif [[ -f "$LAUNCH_ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$LAUNCH_ENV_FILE" 2>/dev/null || true
    set +a
    ENV_SOURCE="上次启动记录 ($LAUNCH_ENV_FILE)"
    apply_start_defaults
  else
    load_env_file
    if [[ -f "$ENV_FILE" ]]; then
      ENV_SOURCE="env 文件 ($ENV_FILE)"
    fi
    # 未运行时：展示「若现在 start 会怎样」
    apply_start_defaults
  fi
}

print_process_status() {
  local pids pid
  pids=$(find_bridge_pids || true)
  if [[ -z "${pids//[$'\n']/}" ]]; then
    kv "进程" "${RED}未运行${NC}"
    return 1
  fi
  for pid in $pids; do
    local etime rss cmd
    etime=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ' || echo "?")
    rss=$(ps -o rss= -p "$pid" 2>/dev/null | tr -d ' ' || echo "0")
    # RSS KB → MB
    if [[ "$rss" =~ ^[0-9]+$ ]]; then
      rss=$(awk -v k="$rss" 'BEGIN{printf "%.1f MB", k/1024}')
    fi
    cmd=$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | sed 's/ $//' || echo "python main.py")
    kv "进程" "${GREEN}运行中${NC}  PID=$pid  运行时长=$etime  内存=$rss"
    kv "命令" "${DIM}${cmd:0:100}${NC}"
  done
  if [[ -f "$PID_FILE" ]]; then
    kv "PID 文件" "$PID_FILE ($(cat "$PID_FILE"))"
  fi
  return 0
}

print_module_flags() {
  hdr "功能开关"
  kv "配置来源" "${ENV_SOURCE:-未知}"

  kv "OpenClaw"     "$(flag_label "${OPENCLAW_ENABLE:-}")  OPENCLAW_ENABLE=${OPENCLAW_ENABLE:-}"
  kv "Phone Web UI" "$(flag_label "${PHONE_ENABLE:-}")  PHONE_ENABLE=${PHONE_ENABLE:-}"
  kv "API Server"   "$(flag_label "${API_SERVER_ENABLE:-}")  API_SERVER_ENABLE=${API_SERVER_ENABLE:-}"
  kv "小智 AI"      "$(flag_label "${XIAOZHI_ENABLE:-}")  XIAOZHI_ENABLE=${XIAOZHI_ENABLE:-}"
  kv "OpenAI 兼容"  "$(flag_label "${OPENAI_ENABLE:-}")  OPENAI_ENABLE=${OPENAI_ENABLE:-}"
  kv "音箱麦输入"   "$(flag_label "${AUDIO_INPUT_ENABLE:-}")  AUDIO_INPUT_ENABLE=${AUDIO_INPUT_ENABLE:-}"
  kv "API 监听"     "${API_SERVER_HOST:-?}:${API_SERVER_PORT:-?}"
  if truthy "${PHONE_ENABLE:-}"; then
    kv "Phone 端口"   "${PHONE_HOST:-0.0.0.0}:${PHONE_PORT:-8767} (config/env)"
  fi
  if truthy "${PHONE_ENABLE:-}" && truthy "${AUDIO_INPUT_ENABLE:-}"; then
    info "提示: PHONE=ON 时音箱本地自定义唤醒词 KWS 会跳过，唤醒走手机"
  fi
}

print_ports() {
  hdr "端口监听"
  port_status_line "音箱音频 WS" 4399 "native open_xiaoai_server"
  port_status_line "HTTP API"    "${API_SERVER_PORT:-9092}" "API_SERVER"
  port_status_line "Phone HTTPS" "${PHONE_PORT:-8767}" "手机 Web / WSS"
  port_status_line "OpenClaw GW" 18789 "外部网关（本脚本不启动）"
}

print_health() {
  hdr "健康检查"
  local port="${API_SERVER_PORT:-9092}"
  if ! truthy "${API_SERVER_ENABLE:-}"; then
    warn "API Server 未启用，跳过 HTTP 探测"
    return
  fi
  if ! process_running; then
    warn "进程未运行，跳过 HTTP 探测"
    return
  fi

  local health speakers status
  health=$(http_probe "http://127.0.0.1:${port}/api/health")
  local hcode="${health%%|*}"
  local hbody="${health#*|}"
  if [[ "$hcode" == "200" ]]; then
    ok "API /api/health  → HTTP $hcode  ${DIM}${hbody:0:80}${NC}"
  else
    warn "API /api/health  → HTTP $hcode"
  fi

  speakers=$(http_probe "http://127.0.0.1:${port}/api/speakers")
  local scode="${speakers%%|*}"
  local sbody="${speakers#*|}"
  if [[ "$scode" == "200" ]]; then
    ok "API /api/speakers → HTTP $scode"
    # 尽量解析 online
    if command -v python3 >/dev/null 2>&1; then
      python3 - "$sbody" <<'PY' 2>/dev/null || true
import json, sys
raw = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    data = json.loads(raw)
except Exception:
    sys.exit(0)
# 兼容 {success,data} 或直接 list/dict
if isinstance(data, dict) and "data" in data:
    data = data["data"]
devices = []
if isinstance(data, dict):
    devices = data.get("devices") or data.get("speakers") or []
elif isinstance(data, list):
    devices = data
if not devices:
    print("    (无设备列表)")
else:
    for d in devices:
        if not isinstance(d, dict):
            continue
        name = d.get("name") or d.get("id") or d.get("sn") or "?"
        online = d.get("online")
        flag = "在线" if online else "离线"
        print(f"    - {name}: {flag}  id={d.get('id','')} sn={d.get('sn','')}")
PY
    fi
  else
    warn "API /api/speakers → HTTP $scode"
  fi
}

print_config_snapshot() {
  hdr "config.py 关键配置"
  local py
  py=$(resolve_python)
  # shellcheck disable=SC2086
  $py - <<'PY' 2>/dev/null || warn "无法读取 config.py（依赖未就绪？）"
import os, sys
sys.path.insert(0, os.getcwd())
try:
    from core.utils.config_loader import load_config_module
    mod = load_config_module()
    cfg = getattr(mod, "APP_CONFIG", {}) or {}
except Exception as e:
    try:
        from config import APP_CONFIG as cfg
    except Exception as e2:
        print(f"  加载失败: {e} / {e2}")
        sys.exit(0)

def g(path, default="—"):
    cur = cfg
    for k in path.split("."):
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k, default)
        if cur is default:
            return default
    return cur if cur not in (None, "") else default

def onoff(v):
    return "ON" if v else "OFF"

print(f"  唤醒词                {g('wakeup.keywords')}")
print(f"  唤醒超时              {g('wakeup.timeout')} s")
print(f"  VAD threshold         {g('vad.threshold')}")
print(f"  VAD min_speech        {g('vad.min_speech_duration')} ms")
print(f"  VAD onset             {g('vad.min_speech_onset_ms')} ms")
print(f"  VAD min_silence       {g('vad.min_silence_duration')} ms")
print(f"  ASR 模型              {g('asr.model')}")
print(f"  ASR language          {g('asr.language')}")
print(f"  ASR require_cjk       {g('asr.require_cjk')}")
print(f"  OpenClaw URL          {g('openclaw.url')}")
print(f"  OpenClaw session      {g('openclaw.session_key')}")
print(f"  OpenClaw input_mode   {g('openclaw.input_mode')}")
print(f"  OpenClaw TTS speaker  {g('openclaw.tts_speaker')}")
print(f"  OpenAI base_url       {g('openai.base_url')}")
print(f"  OpenAI input_mode     {g('openai.input_mode')}")
print(f"  TTS 默认音色          {g('tts.doubao.default_speaker')}")
print(f"  TTS 格式/流式         {g('tts.doubao.audio_format')} / stream={g('tts.doubao.stream')}")
phone = g("phone", {}) or {}
if isinstance(phone, dict):
    print(f"  phone.port            {phone.get('port', '—')}")
    print(f"  phone.max_sessions    {phone.get('max_sessions', '—')}")
    print(f"  phone.uplink_settle   {phone.get('uplink_settle_ms', '—')} ms")
speakers = g("speakers", []) or []
if isinstance(speakers, list) and speakers:
    names = ", ".join(
        f"{s.get('name') or s.get('id')}({s.get('sn','')})"
        for s in speakers if isinstance(s, dict)
    )
    print(f"  配置音箱              {names}")
# 身份文件
ident = g("openclaw.identity_path")
exists = os.path.isfile(str(ident)) if ident != "—" else False
print(f"  OpenClaw 身份文件     {ident}  [{'存在' if exists else '缺失'}]")
doubao_id = g("tts.doubao.app_id")
ak = g("tts.doubao.access_key")
tts_ok = doubao_id not in ("—", "xxxxx", "") and ak not in ("—", "xxxxxx", "")
print(f"  豆包 TTS 凭据         {'已配置' if tts_ok else '未配置/占位'}")
PY
}

print_files() {
  hdr "运行时文件"
  kv "env 文件" "$ENV_FILE$( [[ -f "$ENV_FILE" ]] && echo " (存在)" || echo " (不存在，用内置默认)" )"
  kv "launch 记录" "$LAUNCH_ENV_FILE$( [[ -f "$LAUNCH_ENV_FILE" ]] && echo " (存在)" || echo " (尚无)" )"
  kv "日志" "$LOG_FILE$( [[ -f "$LOG_FILE" ]] && echo " ($(wc -l <"$LOG_FILE" | tr -d ' ') 行)" || echo " (尚无)" )"
  kv "PID 文件" "$PID_FILE"
  if [[ -f "$LOG_FILE" ]]; then
    local last
    last=$(tail -n 1 "$LOG_FILE" 2>/dev/null || true)
    [[ -n "$last" ]] && kv "日志末行" "${DIM}${last:0:100}${NC}"
  fi
}

cmd_status() {
  local verbose=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -v|--verbose) verbose=1; shift ;;
      *) shift ;;
    esac
  done

  load_saved_or_current_env

  printf '%s\n' "${BOLD}========================================${NC}"
  printf '%s  XiaoAI Phone Bridge 状态%s\n' "$BOLD" "$NC"
  printf '%s\n' "${BOLD}========================================${NC}"
  kv "项目目录" "$ROOT"
  kv "时间" "$(date '+%Y-%m-%d %H:%M:%S')"

  hdr "进程"
  print_process_status || true

  print_module_flags
  print_ports
  print_health
  print_config_snapshot
  print_files

  if [[ "$verbose" == "1" ]] && [[ -f "$LOG_FILE" ]]; then
    hdr "最近日志 (20 行)"
    tail -n 20 "$LOG_FILE" | sed 's/^/  /'
  fi
  echo ""
}

cmd_env_show() {
  load_env_file
  apply_start_defaults
  hdr "将要用于 start 的环境"
  if [[ -f "$ENV_FILE" ]]; then
    ok "已加载 $ENV_FILE"
  else
    warn "无 $ENV_FILE，使用内置默认（可: cp scripts/bridge.env.example scripts/bridge.env）"
  fi
  echo ""
  kv "OPENCLAW_ENABLE"     "${OPENCLAW_ENABLE}  $(flag_label "$OPENCLAW_ENABLE")"
  kv "PHONE_ENABLE"        "${PHONE_ENABLE}  $(flag_label "$PHONE_ENABLE")"
  kv "API_SERVER_ENABLE"   "${API_SERVER_ENABLE}  $(flag_label "$API_SERVER_ENABLE")"
  kv "XIAOZHI_ENABLE"      "${XIAOZHI_ENABLE}  $(flag_label "$XIAOZHI_ENABLE")"
  kv "OPENAI_ENABLE"       "${OPENAI_ENABLE}  $(flag_label "$OPENAI_ENABLE")"
  kv "AUDIO_INPUT_ENABLE"  "${AUDIO_INPUT_ENABLE}  $(flag_label "$AUDIO_INPUT_ENABLE")"
  kv "API_SERVER_HOST"     "${API_SERVER_HOST}"
  kv "API_SERVER_PORT"     "${API_SERVER_PORT}"
  echo ""
}

cmd_help() {
  cat <<EOF
${BOLD}XiaoAI Phone Bridge 管理脚本${NC}

用法:
  $0 <命令> [选项]

命令:
  ${GREEN}start${NC} [--sync] [--fg]   后台启动（--sync 先 uv sync；--fg 前台）
  ${GREEN}stop${NC}                    停止
  ${GREEN}restart${NC} [--sync]        重启
  ${GREEN}status${NC} [-v]             状态（-v 附带最近日志）
  ${GREEN}logs${NC} [-f] [-n N]        查看日志（-f 跟踪）
  ${GREEN}env${NC}                     显示将生效的开关配置
  ${GREEN}run${NC}                     前台启动（同 start --fg）
  ${GREEN}help${NC}                    帮助

环境文件:
  scripts/bridge.env          启动开关（复制 example 后修改）
  scripts/bridge.env.example  模板

示例:
  cp scripts/bridge.env.example scripts/bridge.env
  $0 start
  $0 status
  $0 logs -f
  $0 restart
  PHONE_ENABLE=0 $0 start     # 临时关手机网关

默认开关（无 bridge.env 时）:
  OPENCLAW=ON  PHONE=ON  API=ON  小智=OFF  OpenAI=OFF  音箱麦=ON
EOF
}

# ---------- main ----------
main() {
  local cmd="${1:-status}"
  shift || true
  case "$cmd" in
    start)   cmd_start "$@" ;;
    stop)    cmd_stop "$@" ;;
    restart) cmd_restart "$@" ;;
    status|st) cmd_status "$@" ;;
    logs|log)  cmd_logs "$@" ;;
    env)     cmd_env_show "$@" ;;
    run|fg)  cmd_start --fg "$@" ;;
    help|-h|--help) cmd_help ;;
    *)
      err "未知命令: $cmd"
      cmd_help
      exit 1
      ;;
  esac
}

main "$@"
