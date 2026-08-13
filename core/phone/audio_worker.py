"""PhoneAudioWorker：在独立线程中处理 PCM → Silero fan-out → KWS/VAD。"""

from __future__ import annotations

import queue
import threading
from typing import TYPE_CHECKING, Callable

from core.utils.logger import logger

if TYPE_CHECKING:
    from core.phone.kws import PhoneKWS
    from core.phone.vad import PhoneVAD


class PhoneAudioWorker:
    """线程安全队列消费 PCM，禁止在 MainApp.loop 上跑 ONNX。"""

    def __init__(
        self,
        phone_vad: "PhoneVAD",
        phone_kws: "PhoneKWS",
        *,
        name: str = "phone-audio-worker",
    ):
        self._vad = phone_vad
        self._kws = phone_kws
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=200)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._name = name
        self._process_enabled = True

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=self._name, daemon=True
        )
        self._thread.start()
        logger.info("PhoneAudioWorker started", module="PhoneAudio")

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        # 清空积压音频，尽快释放 PCM 缓冲
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def set_process_enabled(self, enabled: bool) -> None:
        """TTS 期间关闭处理；控制帧仍由 session 处理。"""
        self._process_enabled = enabled
        if not enabled:
            # 丢弃积压
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

    def enqueue(self, pcm: bytes) -> None:
        if not pcm or not self._process_enabled:
            return
        try:
            self._queue.put_nowait(pcm)
        except queue.Full:
            # 丢弃最旧
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(pcm)
            except queue.Full:
                logger.debug("PhoneAudioWorker queue full, drop", module="PhoneAudio")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                if self._stop.is_set():
                    break
                continue
            if not self._process_enabled:
                continue
            try:
                scored = self._vad.feed_pcm(item)
                for prob, frame in scored:
                    self._kws.feed_frame(frame, speech_prob=prob)
            except Exception as exc:
                logger.error(
                    f"PhoneAudioWorker process error: {exc}",
                    module="PhoneAudio",
                )
