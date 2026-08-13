"""手机连续对话控制器：PhoneVAD → ASR → OpenClaw/OpenAI → 音箱 TTS。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

import open_xiaoai_server

from core.external_conversation import ExternalConversationController
from core.openai import OpenAIManager
from core.openclaw import OpenClawManager
from core.phone.protocol import PhoneState
from core.ref import get_speaker
from core.utils.logger import logger

if TYPE_CHECKING:
    from core.phone.session import PhoneSession


class PhoneConversationController(ExternalConversationController):
    """始终使用手机麦 local VAD/ASR，忽略 openclaw.input_mode。"""

    def __init__(
        self,
        session: "PhoneSession",
        backend: Literal["openclaw", "openai"] = "openclaw",
    ):
        if backend == "openai":
            self.CONFIG_PREFIX = "openai"
            self.BACKEND_NAME = "OpenAI"
            self.LOG_MODULE = "Phone OpenAI Conv"
            self.WAKEUP_SOURCE = "openai"
            self.MANAGER = OpenAIManager
        else:
            self.CONFIG_PREFIX = "openclaw"
            self.BACKEND_NAME = "OpenClaw"
            self.LOG_MODULE = "Phone OpenClaw Conv"
            self.WAKEUP_SOURCE = "openclaw"
            self.MANAGER = OpenClawManager

        super().__init__()
        self.session = session
        self._exit_requested = False
        self._interrupt_requested = False

    def uses_xiaoai_asr(self) -> bool:
        # D11：永远不走小爱原生 ASR
        return False

    def request_exit(self, reason: str = "") -> None:
        logger.info(f"Exit requested: {reason}", module=self.LOG_MODULE)
        self._exit_requested = True
        self.active = False
        # 结束 wait_speech，但不 cancel 任务（否则 after_wakeup 会被跳过）
        try:
            self.session.vad.abort_wait()
        except Exception:
            self._cancel_vad_future()
        if self._playback_token is not None:
            open_xiaoai_server.stop_tts_playback(self._playback_token)
            self._playback_token = None

    def request_interrupt(self) -> None:
        logger.info("Interrupt requested (UI)", module=self.LOG_MODULE)
        self._interrupt_requested = True
        if self._playback_token is not None:
            open_xiaoai_server.stop_tts_playback(self._playback_token)
            self._playback_token = None
        speaker = get_speaker()
        if speaker and self._loop:
            asyncio.run_coroutine_threadsafe(
                speaker.stop_device_audio(), self._loop
            )

    async def start(self):
        if self.active:
            logger.warning("Already active, ignoring start()", module=self.LOG_MODULE)
            return
        self.active = True
        self._exit_requested = False
        self._interrupt_requested = False
        self._loop = asyncio.get_running_loop()

        self.session.controller = self
        self.session.enter_conversation_mode(self.WAKEUP_SOURCE)
        await self.session.send_state()

        # 将 TTS/提示音路由到手机选定的音箱
        try:
            await self._apply_playback_target()
        except RuntimeError as exc:
            logger.error(str(exc), module=self.LOG_MODULE)
            self.active = False
            try:
                await self.session.force_idle(reason="speaker_offline")
            except Exception:
                pass
            return

        logger.info(
            f"🎙️ 进入手机 {self.BACKEND_NAME} 连续对话 "
            f"target={self.session.target_speaker_id}",
            module=self.LOG_MODULE,
        )

        play_exit_sound = True
        try:
            await self._conversation_loop()
        except asyncio.CancelledError:
            # 外部 cancel（如小爱打断）：不播再见音
            # 退出词路径不应再抛 CancelledError；若仍收到且已 request_exit，仍播再见
            logger.info("Conversation cancelled", module=self.LOG_MODULE)
            if not self._exit_requested:
                play_exit_sound = False
                raise
        except Exception as exc:
            logger.error(
                f"Conversation loop error: {type(exc).__name__}: {exc}",
                module=self.LOG_MODULE,
            )
            play_exit_sound = False
        finally:
            # 正常 exit / 超时 / KWS 再见：播 after_wakeup（小助手再见等）
            if play_exit_sound or self._exit_requested:
                try:
                    logger.info("Playing exit prompt (after_wakeup)", module=self.LOG_MODULE)
                    await self._call_after_wakeup()
                except Exception as exc:
                    logger.warning(
                        f"after_wakeup error: {exc}",
                        module=self.LOG_MODULE,
                    )
            self.stop()
            try:
                await self.session.force_idle(reason="conversation_end")
            except Exception:
                pass
            try:
                from core.devices import set_playback_speaker

                await set_playback_speaker(None)
            except Exception:
                pass

    def stop(self):
        was_active = self.active or self._playback_token is not None
        self.active = False
        self._cancel_vad_future()
        if self._playback_token is not None:
            open_xiaoai_server.stop_tts_playback(self._playback_token)
            self._playback_token = None
        if was_active or self._exit_requested:
            logger.info(
                f"👋 退出手机 {self.BACKEND_NAME} 连续对话",
                module=self.LOG_MODULE,
            )

    async def _apply_playback_target(self) -> None:
        from core.devices import list_speakers, set_playback_speaker

        target = self.session.target_speaker_id
        info = await list_speakers()
        online = [d for d in info.get("devices") or [] if d.get("online")]

        if not target:
            if len(online) == 0:
                raise RuntimeError("no speaker online")
            if len(online) == 1:
                # 唯一在线设备：自动绑定
                only = str(online[0].get("id") or online[0].get("sn") or "")
                self.session.target_speaker_id = only
                target = only
            else:
                speaker = get_speaker()
                if speaker:
                    # 会打到 default，仅作提示
                    await speaker.play(text="请先在手机上选择音箱")
                raise RuntimeError("multiple speakers online; select target first")

        ok = await set_playback_speaker(target)
        if not ok:
            speaker = get_speaker()
            if speaker:
                # 尽量在任意在线设备上提示
                await speaker.play(text="目标音箱未连接")
            raise RuntimeError(f"target speaker offline: {target}")

    async def _conversation_loop(self):
        # 进入时播 notify（音箱），期间静音手机上行
        await self._stop_recording()
        await self._play_notify()
        await self._start_recording()
        # 开麦保护窗：丢弃 AGC/底噪尖峰，避免「还没说话就识别」
        await self._settle_after_unmute()

        while self.active and not self._exit_requested:
            result = await self._run_one_turn_with_local_asr()
            if result in ("exit", "timeout"):
                break
            if result == "error":
                break
            if self._exit_requested:
                break

    async def _run_one_turn_with_local_asr(self) -> str:
        if self._exit_requested:
            return "exit"

        # 1. PhoneVAD 等语音
        speech_bytes = await self._wait_for_speech(None)
        if self._exit_requested:
            return "exit"
        if speech_bytes is None:
            return "timeout"

        logger.debug(
            f"Got phone speech buffer: {len(speech_bytes)} bytes",
            module=self.LOG_MODULE,
        )

        # 2. ASR（executor，不堵 loop）
        from core.services.audio.asr import ASRService

        self.session.state = PhoneState.THINKING
        await self.session.send_state()

        text = await asyncio.to_thread(
            ASRService.asr, speech_bytes, 16000
        )
        if self._exit_requested:
            return "exit"
        if not text:
            logger.debug("ASR empty, retrying", module=self.LOG_MODULE)
            self.session.state = PhoneState.LISTENING
            await self.session.send_state()
            return "continue"

        await self.session.send_asr(text)
        logger.info(f"ASR: {text}", module=self.LOG_MODULE)

        # 3. 文本退出词
        for kw in self.exit_keywords:
            if kw in text:
                logger.info(f"Exit keyword (ASR): {kw}", module=self.LOG_MODULE)
                return "exit"

        # 4. 发后端
        full_text = text
        if self.backend._rule_prompt:
            full_text = text + "\n" + self.backend._rule_prompt
        run_id = await self.backend._send_and_track(full_text)
        await self._play_send_sound()
        response = await self.backend._wait_response(run_id) if run_id else None
        if self._exit_requested:
            return "exit"
        if response is None:
            logger.warning(
                f"No response from {self.BACKEND_NAME}",
                module=self.LOG_MODULE,
            )
            speaker = get_speaker()
            if speaker:
                await speaker.play(text="抱歉，我没有收到回复")
            self.session.state = PhoneState.LISTENING
            await self.session.send_state()
            return "continue"

        # 5. 先把回复全文推到手机 UI（底部滚动），再 TTS（上行硬静音）
        reply = str(response)
        try:
            await self.session.send_agent_reply(reply)
        except Exception as exc:
            logger.debug(f"send_agent_reply: {exc}", module=self.LOG_MODULE)
        await self._stop_recording()
        self._interrupt_requested = False
        await self._play_tts(reply)
        if self._exit_requested:
            return "exit"
        if self._interrupt_requested:
            # 打断后重新听，不退出
            await self._play_notify()
            await self._start_recording()
            await self._settle_after_unmute()
            return "continue"
        await self._play_notify()
        await self._start_recording()
        await self._settle_after_unmute()
        return "continue"

    async def _settle_after_unmute(self) -> None:
        """开麦后短暂丢弃音频，清掉 AGC 尖峰与提示音残余。"""
        settle_ms = int(
            self.config.get_app_config("phone.uplink_settle_ms", 150) or 0
        )
        if settle_ms <= 0:
            return
        try:
            await asyncio.sleep(settle_ms / 1000.0)
            self.session.vad.reset()
            self.session.vad.set_enabled(True)
        except Exception as exc:
            logger.debug(f"settle after unmute: {exc}", module=self.LOG_MODULE)

    async def _wait_for_speech(self, vad) -> bytes | None:
        """使用 PhoneVAD，忽略 speaker get_vad()。退出时返回 None。"""
        if self._exit_requested:
            return None
        result = await self.session.vad.wait_speech(timeout=self.timeout)
        if self._exit_requested:
            return None
        return result

    def _cancel_vad_future(self):
        try:
            self.session.vad.abort_wait()
        except Exception:
            try:
                self.session.vad.reset()
            except Exception:
                pass

    async def _stop_recording(self):
        """静音手机上行（非音箱 arecord）。"""
        await self.session.set_uplink_muted(True)

    async def _start_recording(self):
        await self.session.set_uplink_muted(False)

    async def _wait_for_silence(self, vad):
        await self.session.vad.wait_silence(0.2)
