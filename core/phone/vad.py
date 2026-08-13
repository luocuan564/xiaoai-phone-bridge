"""PhoneVAD：私有 Silero + 帧泵，不使用 GlobalStream / EventManager。"""

from __future__ import annotations

import asyncio
import threading

import numpy as np

from core.phone.protocol import SILERO_FRAME_BYTES, SILERO_FRAME_SAMPLES
from core.services.audio.vad.silero import OnnxWrapper
from core.utils.config import ConfigManager
from core.utils.file import get_model_file_path
from core.utils.logger import logger


class PhoneSilero:
    """私有 OnnxWrapper，禁止使用进程级 Silero 单例。"""

    def __init__(self, model_path: str | None = None):
        path = model_path or get_model_file_path("silero_vad.onnx")
        self.model = OnnxWrapper(path=path)

    def prob(self, frames_512_s16le: bytes, sample_rate: int = 16000) -> float | None:
        """对 512 样本 s16le 帧打分，返回 speech probability。"""
        if len(frames_512_s16le) != SILERO_FRAME_BYTES:
            return None
        try:
            audio_int16 = np.frombuffer(frames_512_s16le, dtype=np.int16)
            audio_float32 = audio_int16.astype(np.float32) / 32768.0
            return float(self.model(audio_float32, sample_rate).item())
        except Exception as exc:
            logger.debug(f"PhoneSilero.prob error: {exc}", module="PhoneVAD")
            return None

    def reset(self) -> None:
        self.model.reset_states()

    def close(self) -> None:
        """释放私有 ONNX InferenceSession 引用。"""
        self.model = None


class PhoneVAD:
    """基于手机 ring-buffer PCM 的 Silero VAD 状态机。

    关键语义：
    - min_speech_duration 只统计「真实语音帧」总时长，不含前后静音填充
    - min_speech_onset_ms 要求连续语音达到该时长后才进入 in_speech，抑制单帧毛刺
    """

    FRAME_SAMPLES = SILERO_FRAME_SAMPLES
    FRAME_BYTES = SILERO_FRAME_BYTES

    def __init__(self, silero: PhoneSilero | None = None):
        self._silero = silero or PhoneSilero()
        self._remainder = bytearray()
        self._lock = threading.Lock()

        self.sample_rate = 16000
        self.threshold = 0.35
        self.min_speech_duration = 400
        self.min_silence_duration = 1200
        # 连续语音 onset，约 3 帧 @32ms
        self.min_speech_onset_ms = 96

        self._speech_count = 0
        self._silence_count = 0
        self._active_speech_bytes = 0
        self._speech_frames: list[bytes] = []
        self._silence_frames: list[bytes] = []
        self._onset_frames: list[bytes] = []
        self._in_speech = False
        self._enabled = False
        self._muted = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._speech_future: asyncio.Future | None = None
        self._silence_future: asyncio.Future | None = None

        self.apply_runtime_config()

    @property
    def silero(self) -> PhoneSilero:
        return self._silero

    def apply_runtime_config(self) -> None:
        config = ConfigManager.instance().get_app_config("vad", {}) or {}
        self.threshold = float(config.get("threshold", 0.35))
        self.min_speech_duration = int(config.get("min_speech_duration", 400))
        self.min_silence_duration = int(config.get("min_silence_duration", 1200))
        self.min_speech_onset_ms = int(config.get("min_speech_onset_ms", 96))

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled
            if not enabled:
                self._reset_state_unlocked()

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = muted
            if muted:
                self._reset_state_unlocked()
                self._remainder.clear()
                self._silero.reset()

    def reset(self) -> None:
        """层切换 / mute / force_idle 时必须调用。"""
        with self._lock:
            self._remainder.clear()
            self._reset_state_unlocked()
            self._silero.reset()
        self._cancel_futures()

    def _reset_state_unlocked(self) -> None:
        self._speech_count = 0
        self._silence_count = 0
        self._active_speech_bytes = 0
        self._speech_frames = []
        self._silence_frames = []
        self._onset_frames = []
        self._in_speech = False

    def _ms_to_bytes(self, ms: int) -> int:
        return int(ms * self.sample_rate / 1000 * 2)

    def feed_pcm(self, pcm: bytes) -> list[tuple[float, bytes]]:
        """喂入任意长度 PCM，分帧打分并驱动 VAD；返回 (prob, frame512) 供 KWS fan-out。"""
        scored: list[tuple[float, bytes]] = []
        if not pcm:
            return scored
        with self._lock:
            if self._muted:
                return scored
            self._remainder.extend(pcm)
            frames: list[bytes] = []
            while len(self._remainder) >= self.FRAME_BYTES:
                frame = bytes(self._remainder[: self.FRAME_BYTES])
                del self._remainder[: self.FRAME_BYTES]
                frames.append(frame)

        for frame in frames:
            p = self._silero.prob(frame)
            if p is None:
                continue
            scored.append((p, frame))
            self._consume_scored_frame(p, frame)
        return scored

    def feed_frame_prob(self, prob: float, frame: bytes) -> None:
        """消费已打分帧（worker 已 fan-out 时使用）。"""
        self._consume_scored_frame(prob, frame)

    def _consume_scored_frame(self, prob: float, frame: bytes) -> None:
        with self._lock:
            if self._muted or not self._enabled:
                return

            is_speech = prob >= self.threshold
            min_speech_bytes = self._ms_to_bytes(self.min_speech_duration)
            min_silence_bytes = self._ms_to_bytes(self.min_silence_duration)
            onset_bytes = max(self.FRAME_BYTES, self._ms_to_bytes(self.min_speech_onset_ms))

            if is_speech:
                self._silence_count = 0
                if not self._in_speech:
                    # onset：连续语音帧凑够时长才真正开段，避免单帧噪声
                    self._onset_frames.append(frame)
                    onset_len = sum(len(f) for f in self._onset_frames)
                    if onset_len < onset_bytes:
                        return
                    self._speech_frames.extend(self._silence_frames)
                    self._silence_frames = []
                    self._speech_frames.extend(self._onset_frames)
                    self._active_speech_bytes = onset_len
                    self._onset_frames = []
                    self._in_speech = True
                    self._speech_count = self._active_speech_bytes
                    logger.debug(
                        f"speech onset confirmed ({self._active_speech_bytes} bytes)",
                        module="PhoneVAD",
                    )
                else:
                    self._speech_frames.append(frame)
                    self._active_speech_bytes += len(frame)
                    self._speech_count = self._active_speech_bytes
                return

            # 静音帧：打断未完成的 onset
            if not self._in_speech:
                if self._onset_frames:
                    logger.debug("speech onset aborted by silence", module="PhoneVAD")
                self._onset_frames = []
                self._speech_count = 0
                self._silence_frames.append(frame)
                # 静音缓冲最多 1s（前置 padding）
                max_sil = self.sample_rate * 2
                total = sum(len(f) for f in self._silence_frames)
                while total > max_sil and self._silence_frames:
                    dropped = self._silence_frames.pop(0)
                    total -= len(dropped)
                return

            # 已在语音段：尾部静音计入缓冲，按真实语音时长判定是否有效
            self._speech_frames.append(frame)
            self._silence_count += len(frame)
            self._speech_count = 0
            if self._silence_count < min_silence_bytes:
                return

            if self._active_speech_bytes >= min_speech_bytes:
                utterance = b"".join(self._speech_frames)
                active = self._active_speech_bytes
                self._reset_state_unlocked()
                logger.debug(
                    f"utterance end: active_speech={active}B total={len(utterance)}B",
                    module="PhoneVAD",
                )
                self._resolve_speech(utterance)
            else:
                logger.debug(
                    f"drop short blip: active_speech={self._active_speech_bytes}B "
                    f"< min={min_speech_bytes}B",
                    module="PhoneVAD",
                )
                self._reset_state_unlocked()

    def _resolve_speech(self, utterance: bytes) -> None:
        loop = self._loop
        fut = self._speech_future
        if loop and fut and not fut.done():
            loop.call_soon_threadsafe(fut.set_result, utterance)

    def _resolve_silence(self) -> None:
        loop = self._loop
        fut = self._silence_future
        if loop and fut and not fut.done():
            loop.call_soon_threadsafe(fut.set_result, True)

    def _cancel_futures(self) -> None:
        loop = self._loop
        for attr in ("_speech_future", "_silence_future"):
            fut = getattr(self, attr)
            if fut and not fut.done() and loop:
                # 用 set_result(None) 而非 cancel，避免对话协程收到 CancelledError
                # 被误当成 task 取消、跳过 after_wakeup 再见音
                loop.call_soon_threadsafe(self._safe_set_result, fut, None)
            setattr(self, attr, None)

    @staticmethod
    def _safe_set_result(fut: asyncio.Future, value) -> None:
        if not fut.done():
            fut.set_result(value)

    def abort_wait(self) -> None:
        """主动结束 wait_speech（退出词/UI 再见），不抛 CancelledError。"""
        with self._lock:
            self._remainder.clear()
            self._reset_state_unlocked()
            self._enabled = False
        self._cancel_futures()

    def close(self) -> None:
        """断开时释放所有缓冲与私有 Silero 会话。"""
        self._cancel_futures()
        with self._lock:
            if self._silero is None:
                return
            self._remainder.clear()
            self._reset_state_unlocked()
            self._enabled = False
            self._muted = False
            self._silero.close()
            self._silero = None
        self._loop = None

    async def wait_speech(self, timeout: float) -> bytes | None:
        """等待完整语音段，超时/中止返回 None。"""
        if not self._loop:
            self._loop = asyncio.get_running_loop()
        self.set_enabled(True)
        self._speech_future = self._loop.create_future()
        try:
            return await asyncio.wait_for(self._speech_future, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self._speech_future = None

    async def wait_silence(self, timeout: float = 1.0) -> bool:
        """可选：等待环境静音（硬静音后通常不需要）。"""
        if not self._loop:
            self._loop = asyncio.get_running_loop()
        # 简化：短 sleep 即可，硬静音路径不依赖此
        try:
            await asyncio.sleep(min(timeout, 0.2))
            return True
        except asyncio.CancelledError:
            raise
