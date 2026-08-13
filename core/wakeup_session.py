import asyncio
import os
from typing import Literal

from core.ref import (
    get_app,
    get_kws,
    get_speaker,
    get_xiaozhi,
)
from core.services.protocols.typing import AbortReason
from core.utils.config import ConfigManager
from core.utils.logger import logger

SessionOwner = Literal["none", "speaker", "phone"]


def _audio_input_enabled() -> bool:
    return os.environ.get("AUDIO_INPUT_ENABLE", "true").strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )


class WakeupSessionManager:
    """Dispatches wakeup events to XiaoZhi, phone, or external backend controllers."""

    def __init__(self):
        self.config = ConfigManager.instance()
        self._openclaw_controller = None
        self._openclaw_task: asyncio.Task | None = None
        self._openai_controller = None
        self._openai_task: asyncio.Task | None = None
        self._phone_controller = None
        self._phone_task: asyncio.Task | None = None
        self._xiaozhi_future: asyncio.Future | None = None
        self._session_owner: SessionOwner = "none"
        self._wakeup_lock: asyncio.Lock | None = None

    def _get_loop(self):
        app = get_app()
        if app:
            return app.loop
        from core.xiaoai import XiaoAI
        return XiaoAI.async_loop

    def _ensure_lock(self) -> asyncio.Lock:
        if self._wakeup_lock is None:
            self._wakeup_lock = asyncio.Lock()
        return self._wakeup_lock

    def _any_conv_task(self) -> bool:
        for task in (
            self._openclaw_task,
            self._openai_task,
            self._phone_task,
            self._xiaozhi_future,
        ):
            if task is not None and not task.done():
                return True
        return False

    def clear_phone_owner(self, reason: str = "") -> None:
        """PhoneSession force_idle 后清理 owner（若无其它会话）。"""
        logger.debug(f"[Wakeup] clear_phone_owner reason={reason}")
        self._phone_controller = None
        self._phone_task = None
        if not self._any_conv_task():
            self._session_owner = "none"
            kws = get_kws()
            if kws and _audio_input_enabled():
                kws.resume()

    async def _stop_device_playback(self):
        """Stop all audio playback on the device and restart recording."""
        speaker = get_speaker()
        if speaker:
            await speaker.stop_device_audio()
            import open_xiaoai_server
            await open_xiaoai_server.start_recording()
            return

        import open_xiaoai_server
        await open_xiaoai_server.stop_playing()
        await open_xiaoai_server.start_recording()

    def on_interrupt(self):
        logger.info("[Wakeup] XiaoAI wakeup — interrupting active sessions")

        loop = self._get_loop()

        if self._xiaozhi_future and not self._xiaozhi_future.done():
            self._xiaozhi_future.cancel()
        self._xiaozhi_future = None
        xiaozhi = get_xiaozhi()
        if xiaozhi:
            xiaozhi.stop_wakeup_session()

        if self._openclaw_controller and self._openclaw_controller.is_active():
            self._openclaw_controller.stop()
        if self._openclaw_task and not self._openclaw_task.done():
            loop.call_soon_threadsafe(self._openclaw_task.cancel)
        if self._openai_controller and self._openai_controller.is_active():
            self._openai_controller.stop()
        if self._openai_task and not self._openai_task.done():
            loop.call_soon_threadsafe(self._openai_task.cancel)
        if self._phone_controller and self._phone_controller.is_active():
            self._phone_controller.stop()
        if self._phone_task and not self._phone_task.done():
            loop.call_soon_threadsafe(self._phone_task.cancel)

        # 手机会话回到 IDLE
        app = get_app()
        phone_gateway = getattr(app, "phone_gateway", None) if app else None
        if phone_gateway and phone_gateway.session:
            asyncio.run_coroutine_threadsafe(
                phone_gateway.session.force_idle(reason="xiaoai_interrupt"),
                loop,
            )

        asyncio.run_coroutine_threadsafe(self._stop_device_playback(), loop)

        self._session_owner = "none"
        kws = get_kws()
        if kws and _audio_input_enabled():
            kws.resume()

        from core.xiaoai import XiaoAI
        XiaoAI.stop_conversation()

    def on_wakeup(self):
        logger.info("[Wakeup] Wakeup session started")
        xiaozhi = get_xiaozhi()
        if xiaozhi:
            xiaozhi._is_first_round = True
            future = asyncio.run_coroutine_threadsafe(
                xiaozhi.start_wakeup_session(), self._get_loop()
            )
            self._xiaozhi_future = future

            def _clear_future(done_future):
                if self._xiaozhi_future is done_future:
                    self._xiaozhi_future = None
                if not self._any_conv_task():
                    self._session_owner = "none"
                    kws = get_kws()
                    if kws and _audio_input_enabled():
                        kws.resume()

            future.add_done_callback(_clear_future)

    def on_speech(self, speech_buffer: bytes):
        """Called by VAD when speech is detected."""
        pass

    def on_silence(self):
        """Called by VAD when silence is detected."""
        pass

    def consume_openclaw_xiaoai_asr_result(
        self,
        dialog_id: str,
        text: str,
        is_final,
        is_vad_begin,
    ) -> bool:
        """Route XiaoAI native ASR results to the active external backend controller."""
        for controller in (self._openclaw_controller, self._openai_controller):
            if controller and controller.is_active():
                return controller.consume_xiaoai_recognize_result(
                    dialog_id=dialog_id,
                    text=text,
                    is_final=is_final,
                    is_vad_begin=is_vad_begin,
                )
        return False

    def _make_owner_clear_callback(self, task: asyncio.Task, owner_kind: str):
        def _clear(done: asyncio.Task):
            if owner_kind == "phone" and self._phone_task is done:
                self._phone_task = None
                self._phone_controller = None
            elif owner_kind == "openclaw" and self._openclaw_task is done:
                self._openclaw_task = None
                self._openclaw_controller = None
            elif owner_kind == "openai" and self._openai_task is done:
                self._openai_task = None
                self._openai_controller = None
            if not self._any_conv_task():
                self._session_owner = "none"
                kws = get_kws()
                if kws and _audio_input_enabled():
                    kws.resume()

        return _clear

    async def wakeup(self, text, source):
        """Handoff-only lock: before_wakeup + conditional reset + create_task。

        不在锁内 await 多轮对话，保证 contending wake / on_interrupt 可快速接手。
        """
        before_wakeup = self.config.get_app_config("wakeup.before_wakeup")
        kws = get_kws()
        logger.debug(f"[Wakeup] Received wakeup request from {source}: {text}")

        from core.openclaw import OpenClawManager
        default_session_key = self.config.get_app_config("openclaw", {}).get(
            "session_key", "agent:main:xiaoai-phone-bridge"
        )
        OpenClawManager._session_key = default_session_key
        from core.openai import OpenAIManager
        default_openai_session_key = self.config.get_app_config(
            "openai", {}
        ).get("session_key", "default")
        OpenAIManager._session_key = default_openai_session_key

        lock = self._ensure_lock()
        async with lock:
            if kws:
                kws.pause()

            # 手机唤醒：在 before_wakeup 播提示音之前就绑定目标音箱，
            # 否则提示音会打到 default（常是先连上的客厅）。
            if source == "phone_kws":
                await self._bind_phone_playback_target()

            should_wakeup = await before_wakeup(
                get_speaker(),
                text,
                source,
                get_app(),
            )
            logger.info(f"[Wakeup] before_wakeup returned: {should_wakeup}")

            # one-shot（如「让小助手…」返回 None）：不 reset，不占 owner
            if should_wakeup is None:
                if source == "phone_kws":
                    # 未进入连续会话时清掉临时播放绑定，避免后续误播到卧室
                    try:
                        from core.devices import set_playback_speaker
                        await set_playback_speaker(None)
                    except Exception:
                        pass
                if kws and self._session_owner == "none":
                    kws.resume()
                return

            # 连续会话接管
            await self.reset_all_sessions()

            if source == "phone_kws":
                await self._start_phone_conversation(should_wakeup)
                return

            if should_wakeup == "openclaw":
                await self._start_openclaw_conversation()
            elif should_wakeup == "openai":
                await self._start_openai_conversation()
            elif should_wakeup == "xiaozhi":
                self._session_owner = "speaker"
                if kws:
                    kws.pause()
                self.on_wakeup()
            else:
                self._session_owner = "none"
                if kws and _audio_input_enabled():
                    kws.resume()

    async def _bind_phone_playback_target(self) -> bool:
        """把当前手机会话的 target 设为播放 override。失败返回 False。"""
        from core.devices import set_playback_speaker
        from core.ref import get_app

        app = get_app()
        phone_gateway = getattr(app, "phone_gateway", None) if app else None
        session = phone_gateway.session if phone_gateway else None
        if not session:
            logger.warning("[Wakeup] phone_kws but no phone session")
            return False
        target = session.target_speaker_id
        if not target:
            logger.warning("[Wakeup] phone_kws but target_speaker not set")
            return False
        ok = await set_playback_speaker(target)
        if ok:
            logger.info(
                f"[Wakeup] phone playback target bound: {target}",
            )
        else:
            logger.warning(
                f"[Wakeup] failed to bind phone playback target: {target}",
            )
        return ok

    async def _start_phone_conversation(self, backend: str):
        """启动手机侧连续对话（openclaw / openai）。"""
        from core.phone.conversation import PhoneConversationController

        app = get_app()
        phone_gateway = getattr(app, "phone_gateway", None) if app else None
        if not phone_gateway or not phone_gateway.session:
            logger.error("[Wakeup] Phone conversation requested but no session")
            speaker = get_speaker()
            if speaker:
                await speaker.play(text="手机未连接")
            kws = get_kws()
            if kws and _audio_input_enabled():
                kws.resume()
            self._session_owner = "none"
            return

        if backend not in ("openclaw", "openai"):
            # v1 小智等 fallback 应在 before_wakeup 返回 None
            logger.warning(
                f"[Wakeup] Unsupported phone backend: {backend}",
            )
            kws = get_kws()
            if kws and _audio_input_enabled():
                kws.resume()
            self._session_owner = "none"
            return

        kws = get_kws()
        if kws:
            kws.pause()
        self._session_owner = "phone"
        session = phone_gateway.session
        # 再次确保（before_wakeup 已绑过；防止 one-shot 路径后 override 被清）
        await self._bind_phone_playback_target()
        self._phone_controller = PhoneConversationController(
            session, backend=backend  # type: ignore[arg-type]
        )
        self._phone_task = asyncio.create_task(
            self._phone_controller.start(),
            name="phone-conversation",
        )
        self._phone_task.add_done_callback(
            self._make_owner_clear_callback(self._phone_task, "phone")
        )
        # 不 await — 锁外运行多轮对话

    async def _start_openclaw_conversation(self):
        """Start an OpenClaw continuous conversation session (speaker path)."""
        from core.openclaw_conversation import OpenClawConversationController

        kws = get_kws()
        if kws:
            kws.pause()
        self._session_owner = "speaker"
        self._openclaw_controller = OpenClawConversationController()
        self._openclaw_task = asyncio.create_task(
            self._openclaw_controller.start(),
            name="openclaw-conversation",
        )
        self._openclaw_task.add_done_callback(
            self._make_owner_clear_callback(self._openclaw_task, "openclaw")
        )

    async def _start_openai_conversation(self):
        """Start an OpenAI-compatible continuous conversation session."""
        from core.openai_conversation import OpenAIConversationController

        kws = get_kws()
        if kws:
            kws.pause()
        self._session_owner = "speaker"
        self._openai_controller = OpenAIConversationController()
        self._openai_task = asyncio.create_task(
            self._openai_controller.start(),
            name="openai-conversation",
        )
        self._openai_task.add_done_callback(
            self._make_owner_clear_callback(self._openai_task, "openai")
        )

    async def reset_all_sessions(self):
        """Reset all active sessions before starting a new continuous one."""
        from core.xiaoai import XiaoAI
        from core.ref import get_xiaozhi

        XiaoAI.stop_conversation()

        xiaozhi = get_xiaozhi()
        if xiaozhi and xiaozhi.is_connected():
            try:
                await xiaozhi.send_abort_speaking(AbortReason.ABORT)
            except Exception:
                pass

        if self._openclaw_controller and self._openclaw_controller.is_active():
            self._openclaw_controller.stop()
        if self._openclaw_task and not self._openclaw_task.done():
            self._openclaw_task.cancel()
        if self._openai_controller and self._openai_controller.is_active():
            self._openai_controller.stop()
        if self._openai_task and not self._openai_task.done():
            self._openai_task.cancel()
        if self._phone_controller and self._phone_controller.is_active():
            self._phone_controller.stop()
        if self._phone_task and not self._phone_task.done():
            self._phone_task.cancel()

        app = get_app()
        phone_gateway = getattr(app, "phone_gateway", None) if app else None
        if phone_gateway and phone_gateway.session:
            # 不在 reset 时 force_idle 到完全 IDLE 若即将启动新 phone 会话
            # 仍需停掉旧 controller；force_idle 会清 kws mode — 新会话会再 enter
            try:
                if phone_gateway.session.controller:
                    phone_gateway.session.controller = None
            except Exception:
                pass

        await self._stop_device_playback()
        logger.debug("[Wakeup] All sessions reset")


EventManager = WakeupSessionManager()
