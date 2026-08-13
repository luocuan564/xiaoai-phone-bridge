"""PhoneSession：单连接会话状态、环缓冲与 force_idle。"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import json
from typing import TYPE_CHECKING, Any, Callable, Awaitable

from aiohttp import web

from core.phone.audio_worker import PhoneAudioWorker
from core.phone.kws import PhoneKWS
from core.phone.protocol import (
    DEFAULT_SAMPLE_RATE,
    ERROR_AUTH,
    ERROR_BAD_RATE,
    ERROR_PROTOCOL,
    LayerMode,
    MSG_AGENT_REPLY,
    MSG_ASR_FINAL,
    MSG_ERROR,
    MSG_HELLO_ACK,
    MSG_KWS_DETECT,
    MSG_SPEAKERS,
    MSG_STATE,
    MSG_TTS_END,
    MSG_TTS_START,
    PhoneState,
)
from core.phone.vad import PhoneSilero, PhoneVAD
from core.utils.config import ConfigManager
from core.utils.logger import logger

if TYPE_CHECKING:
    from core.phone.conversation import PhoneConversationController


def _release_native_memory() -> None:
    """会话断开后回收循环引用，并让 glibc 把空闲 arena 归还系统。"""
    try:
        gc.collect()
    except Exception:
        pass
    try:
        libc = ctypes.CDLL(None)
        libc.malloc_trim(0)
    except Exception:
        # 非 glibc 平台无 malloc_trim，忽略即可
        pass


class PhoneSession:
    """一个手机 WebSocket 连接对应一个会话（v1 max_sessions=1）。"""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        loop: asyncio.AbstractEventLoop,
        *,
        on_force_idle: Callable[["PhoneSession", str], Awaitable[None]] | None = None,
    ):
        self.ws = ws
        self.loop = loop
        self.state = PhoneState.IDLE
        self.layer = LayerMode.WAKE
        self.uplink_muted = False
        self.authenticated = False
        self.backend_kind: str | None = None  # openclaw | openai
        self.target_speaker_id: str | None = None  # config id / sn
        self._on_force_idle = on_force_idle

        self.silero = PhoneSilero()
        self.vad = PhoneVAD(self.silero)
        self.vad.bind_loop(loop)
        self.kws = PhoneKWS()
        self.worker = PhoneAudioWorker(self.vad, self.kws)
        self.controller: PhoneConversationController | None = None
        self._exit_event = asyncio.Event()
        self._interrupt_event = asyncio.Event()
        self._closed = False

        self.kws.set_detect_callback(self._on_kws_detect)

    def _on_kws_detect(self, text: str, layer: str) -> None:
        # 在 worker 线程回调 → 调度到 MainApp.loop
        self.loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self._handle_kws(text, layer))
        )

    async def _handle_kws(self, text: str, layer: str) -> None:
        await self.send_json(
            {"type": MSG_KWS_DETECT, "text": text, "layer": layer}
        )
        if layer == LayerMode.WAKE.value and self.state == PhoneState.IDLE:
            await self._schedule_wakeup(text)
        elif layer == LayerMode.EXIT.value and self.state in (
            PhoneState.LISTENING,
            PhoneState.THINKING,
            PhoneState.SPEAKING,
        ):
            logger.info(f"Exit KWS: {text}", module="PhoneSession")
            self._exit_event.set()
            if self.controller:
                self.controller.request_exit(reason=f"kws:{text}")

    async def _schedule_wakeup(self, text: str) -> None:
        from core.wakeup_session import EventManager

        # 唤醒前确认目标音箱在线
        if self.target_speaker_id:
            from core.devices import resolve_online_device_id

            online = await resolve_online_device_id(self.target_speaker_id)
            if not online:
                await self.send_json(
                    {
                        "type": MSG_ERROR,
                        "code": "speaker_offline",
                        "message": f"目标音箱未连接: {self.target_speaker_id}",
                    }
                )
                self.state = PhoneState.IDLE
                self.worker.set_process_enabled(True)
                self.vad.set_enabled(False)
                await self.send_state()
                return

        self.state = PhoneState.WAIT_SPEAKER
        # 防止唤醒后继续喂 wake KWS 导致连触发
        self.worker.set_process_enabled(False)
        self.vad.set_enabled(False)
        await self.send_state()
        # fire-and-forget，不阻塞 WS 读循环
        asyncio.create_task(
            EventManager.wakeup(text, source="phone_kws"),
            name="phone-wakeup",
        )

    async def start(self) -> None:
        try:
            self.kws.start()
        except Exception as exc:
            logger.error(f"PhoneKWS start failed: {exc}", module="PhoneSession")
            await self.send_json(
                {"type": MSG_ERROR, "code": "kws_init", "message": str(exc)}
            )
            return
        self.worker.start()
        self.vad.set_enabled(False)

    async def close(self) -> None:
        """终端清理：停线程、释放 KWS/Silero 原生内存。"""
        if self._closed:
            return
        self._closed = True
        try:
            await self.force_idle(reason="disconnect")
        finally:
            self.worker.stop()
            self.kws.stop()
            self.vad.close()
            # 断开引用，避免 session 对象残留 KWS/VAD/controller
            self.silero = None
            self.worker = None
            self.kws = None
            self.controller = None
            self._on_force_idle = None
            _release_native_memory()

    async def force_idle(self, reason: str = "force") -> None:
        logger.info(f"force_idle reason={reason}", module="PhoneSession")
        self._exit_event.set()
        self._interrupt_event.set()
        if self.controller and self.controller.is_active():
            self.controller.stop()
        self.controller = None

        # disconnect 时可选 after_wakeup 由 controller 或 gateway 处理
        self.worker.set_process_enabled(True)
        self.uplink_muted = False
        self.vad.set_muted(False)
        self.vad.reset()
        self.vad.set_enabled(False)
        self.kws.set_mode(LayerMode.WAKE)
        self.kws.reset()
        self.state = PhoneState.IDLE
        self.layer = LayerMode.WAKE
        self.backend_kind = None
        self._exit_event = asyncio.Event()
        self._interrupt_event = asyncio.Event()
        try:
            await self.send_state()
        except Exception:
            pass
        if self._on_force_idle:
            try:
                await self._on_force_idle(self, reason)
            except Exception as exc:
                logger.debug(f"on_force_idle: {exc}", module="PhoneSession")

    def enter_conversation_mode(self, backend: str) -> None:
        """WSM 启动对话后由 controller 调用。"""
        self.backend_kind = backend
        self.layer = LayerMode.EXIT
        self.kws.set_mode(LayerMode.EXIT)
        self.vad.reset()
        self.vad.set_enabled(True)
        self.worker.set_process_enabled(True)
        self.uplink_muted = False
        self.state = PhoneState.LISTENING
        self._exit_event = asyncio.Event()
        self._interrupt_event = asyncio.Event()

    async def set_uplink_muted(self, muted: bool) -> None:
        self.uplink_muted = muted
        self.vad.set_muted(muted)
        self.worker.set_process_enabled(not muted)
        if muted:
            await self.send_json({"type": MSG_TTS_START})
            self.state = PhoneState.SPEAKING
        else:
            await self.send_json({"type": MSG_TTS_END})
            self.vad.reset()
            self.vad.set_enabled(True)
            self.state = PhoneState.LISTENING
        await self.send_state()

    async def send_json(self, obj: dict[str, Any]) -> None:
        if self.ws.closed:
            return
        try:
            await self.ws.send_str(json.dumps(obj, ensure_ascii=False))
        except Exception as exc:
            logger.debug(f"send_json failed: {exc}", module="PhoneSession")

    async def send_state(self) -> None:
        await self.send_json(
            {
                "type": MSG_STATE,
                "state": self.state.value,
                "layer": self.layer.value,
            }
        )

    async def send_asr(self, text: str) -> None:
        await self.send_json({"type": MSG_ASR_FINAL, "text": text})

    async def send_agent_reply(self, text: str) -> None:
        """下发 Agent/OpenClaw 回复全文，供手机 UI 滚动展示。"""
        await self.send_json({"type": MSG_AGENT_REPLY, "text": text or ""})

    async def handle_binary(self, data: bytes) -> None:
        if self.uplink_muted or self.state in (
            PhoneState.WAIT_SPEAKER,
            PhoneState.EXITING,
            PhoneState.SPEAKING,
            PhoneState.THINKING,
        ):
            # WAIT_SPEAKER / SPEAKING 不处理 PCM
            if self.state == PhoneState.SPEAKING or self.uplink_muted:
                return
            if self.state in (PhoneState.WAIT_SPEAKER, PhoneState.EXITING, PhoneState.THINKING):
                return
        self.worker.enqueue(data)

    async def handle_text(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            await self.send_json(
                {"type": MSG_ERROR, "code": ERROR_PROTOCOL, "message": "invalid json"}
            )
            return

        mtype = msg.get("type")
        if mtype == "hello":
            await self._handle_hello(msg)
        elif mtype == "ping":
            await self.send_json({"type": "pong"})
        elif mtype == "list_speakers":
            await self._send_speakers()
        elif mtype == "set_target_speaker":
            await self._handle_set_target(msg)
        elif mtype == "bye":
            if self.state == PhoneState.IDLE:
                return
            self._exit_event.set()
            if self.controller:
                self.controller.request_exit(reason="ui:bye")
            else:
                await self.force_idle(reason="ui_bye")
        elif mtype == "interrupt":
            if self.state == PhoneState.SPEAKING and self.controller:
                self._interrupt_event.set()
                self.controller.request_interrupt()
        else:
            await self.send_json(
                {
                    "type": MSG_ERROR,
                    "code": ERROR_PROTOCOL,
                    "message": f"unknown type: {mtype}",
                }
            )

    async def _handle_hello(self, msg: dict) -> None:
        config = ConfigManager.instance()
        token_required = (config.get_app_config("phone.auth_token", "") or "").strip()
        if token_required:
            if msg.get("token") != token_required:
                await self.send_json(
                    {"type": MSG_ERROR, "code": ERROR_AUTH, "message": "auth failed"}
                )
                await self.ws.close()
                return

        stream_rate = int(msg.get("stream_rate", DEFAULT_SAMPLE_RATE))
        if stream_rate != DEFAULT_SAMPLE_RATE:
            await self.send_json(
                {
                    "type": MSG_ERROR,
                    "code": ERROR_BAD_RATE,
                    "message": f"stream_rate must be {DEFAULT_SAMPLE_RATE}",
                }
            )
            await self.ws.close()
            return

        self.authenticated = True

        # 可选：hello 时带 target_speaker
        target = msg.get("target_speaker") or msg.get("target_speaker_id")
        if isinstance(target, str) and target.strip():
            await self._apply_target_speaker(target.strip(), announce=False)

        # 未指定时：若仅一台在线，自动选中
        if not self.target_speaker_id:
            await self._auto_select_single_speaker()

        await self.send_json(
            {
                "type": MSG_HELLO_ACK,
                "sample_rate": DEFAULT_SAMPLE_RATE,
                "path": "/ws",
                "target_speaker": self.target_speaker_id,
            }
        )
        await self._send_speakers()
        await self.send_state()
        logger.info(
            f"Phone hello ok capture_rate={msg.get('capture_rate')} "
            f"client={msg.get('client')} target={self.target_speaker_id}",
            module="PhoneSession",
        )

    async def _auto_select_single_speaker(self) -> None:
        from core.devices import list_speakers

        info = await list_speakers()
        online = [d for d in info["devices"] if d.get("online")]
        if len(online) == 1:
            await self._apply_target_speaker(
                str(online[0].get("id") or online[0].get("sn")),
                announce=False,
            )

    async def _handle_set_target(self, msg: dict) -> None:
        # 对话进行中禁止切换，避免 TTS 打到半截另一台
        if self.state in (
            PhoneState.WAIT_SPEAKER,
            PhoneState.LISTENING,
            PhoneState.THINKING,
            PhoneState.SPEAKING,
            PhoneState.EXITING,
        ):
            await self.send_json(
                {
                    "type": MSG_ERROR,
                    "code": "busy",
                    "message": "对话进行中无法切换音箱",
                }
            )
            return
        target = msg.get("id") or msg.get("target_speaker") or msg.get("target_speaker_id")
        if not isinstance(target, str) or not target.strip():
            await self.send_json(
                {
                    "type": MSG_ERROR,
                    "code": ERROR_PROTOCOL,
                    "message": "missing target speaker id",
                }
            )
            return
        ok = await self._apply_target_speaker(target.strip(), announce=True)
        if not ok:
            await self.send_json(
                {
                    "type": MSG_ERROR,
                    "code": "speaker_offline",
                    "message": f"音箱未连接: {target}",
                }
            )

    async def _apply_target_speaker(self, logical_id: str, *, announce: bool) -> bool:
        from core.devices import resolve_online_device_id, set_playback_speaker

        online = await resolve_online_device_id(logical_id)
        if not online:
            return False
        self.target_speaker_id = logical_id
        # 选中即预绑定播放路由：唤醒提示音发生在连续对话 start 之前
        await set_playback_speaker(logical_id)
        if announce:
            await self._send_speakers()
            logger.info(
                f"Phone target speaker -> {logical_id} (native={online})",
                module="PhoneSession",
            )
        return True

    async def _send_speakers(self) -> None:
        from core.devices import list_speakers

        info = await list_speakers()
        await self.send_json(
            {
                "type": MSG_SPEAKERS,
                "devices": info.get("devices") or [],
                "default_id": info.get("default_id"),
                "target_speaker": self.target_speaker_id,
            }
        )

    def status_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "layer": self.layer.value,
            "backend": self.backend_kind,
            "muted": self.uplink_muted,
            "target_speaker": self.target_speaker_id,
        }
