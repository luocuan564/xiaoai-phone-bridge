"""音箱连续对话用的本地退出关键词识别（Sherpa KeywordSpotter）。

与唤醒 KWS 分离：仅在 continuous conversation 监听阶段按帧喂入，
命中后立即退出，无需等 VAD 收尾 + ASR 全文识别。
"""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
import sherpa_onnx

from core.utils.config import ConfigManager
from core.utils.file import get_model_file_path
from core.utils.logger import logger


class ExitKeywordSpotter:
    """懒加载单例：exit_keywords.txt → KeywordSpotter。"""

    FRAME_DURATION_MS = 32.0  # 512 samples @ 16kHz

    def __init__(self) -> None:
        self._spotter: sherpa_onnx.KeywordSpotter | None = None
        self._stream = None
        self._started = False
        self._start_lock = threading.Lock()
        self._vad_active = False
        self._vad_silence_frames = 0
        self._vad_min_silence_frames = 15  # ~480ms 尾随静音收尾
        self.vad_threshold = 0.15

    def ensure_started(self) -> bool:
        if self._started:
            return True
        with self._start_lock:
            if self._started:
                return True
            return self._start_unlocked()

    def _start_unlocked(self) -> bool:
        try:
            config = ConfigManager.instance()
            score = float(config.get_app_config("kws.keywords_score", 2.0))
            threshold = float(config.get_app_config("kws.keywords_threshold", 0.2))
            # 退出词可单独覆盖；默认与唤醒相同
            score = float(
                config.get_app_config("openclaw.exit_keywords_score", score)
            )
            threshold = float(
                config.get_app_config("openclaw.exit_keywords_threshold", threshold)
            )
            self.vad_threshold = float(
                config.get_app_config(
                    "kws.vad_threshold",
                    config.get_app_config("vad.threshold", 0.15),
                )
            )
            min_silence_ms = float(
                config.get_app_config("kws.min_silence_duration", 480)
            )
            self._vad_min_silence_frames = max(
                1, int(min_silence_ms / self.FRAME_DURATION_MS)
            )

            tokens = get_model_file_path("tokens.txt")
            encoder = get_model_file_path("encoder.onnx")
            decoder = get_model_file_path("decoder.onnx")
            joiner = get_model_file_path("joiner.onnx")
            exit_file = get_model_file_path("exit_keywords.txt")

            for path in (tokens, encoder, decoder, joiner):
                if not Path(path).is_file():
                    logger.warning(
                        f"Exit KWS missing model file: {path}",
                        module="ExitKWS",
                    )
                    return False

            if not Path(exit_file).is_file():
                # 尽量现生成，失败则用最小占位
                try:
                    from core.services.audio.kws.keywords import (
                        generate_exit_keywords_file,
                    )

                    generate_exit_keywords_file()
                except Exception as exc:
                    logger.warning(
                        f"exit_keywords.txt missing and generate failed: {exc}",
                        module="ExitKWS",
                    )
                if not Path(exit_file).is_file():
                    Path(exit_file).write_text("再 见 @再见\n", encoding="utf-8")

            self._spotter = sherpa_onnx.KeywordSpotter(
                provider="cpu",
                num_threads=1,
                max_active_paths=8,
                keywords_score=score,
                keywords_threshold=threshold,
                num_trailing_blanks=0,
                keywords_file=exit_file,
                tokens=tokens,
                encoder=encoder,
                decoder=decoder,
                joiner=joiner,
            )
            self._stream = self._spotter.create_stream()
            self._started = True
            logger.info(
                f"Exit keyword spotter ready ({exit_file})",
                module="ExitKWS",
            )
            return True
        except Exception as exc:
            logger.error(
                f"Failed to start exit keyword spotter: {exc}",
                module="ExitKWS",
            )
            self._started = False
            return False

    def reset(self) -> None:
        """新一轮监听前重置 stream / VAD 门控状态。"""
        self._vad_active = False
        self._vad_silence_frames = 0
        if self._spotter is not None:
            self._stream = self._spotter.create_stream()

    def feed_frame(
        self,
        frame_s16le: bytes,
        speech_prob: float | None = None,
    ) -> str | None:
        """喂入一帧 512-sample PCM（int16 LE）。

        与音箱唤醒 KWS 相同：语音激活 + 尾随静音收尾；命中返回小写文本。
        speech_prob 为 None 时跳过 VAD 门控（由调用方保证帧来自语音段）。
        """
        if not self.ensure_started() or not self._spotter or not self._stream:
            return None

        if len(frame_s16le) != 512 * 2:
            return None

        is_speech = speech_prob is None or speech_prob >= self.vad_threshold
        if is_speech:
            if not self._vad_active:
                self._vad_active = True
            self._vad_silence_frames = 0
            return self._decode_frame(frame_s16le)

        if not self._vad_active:
            return None

        self._vad_silence_frames += 1
        if self._vad_silence_frames <= self._vad_min_silence_frames:
            return self._decode_frame(frame_s16le)

        # 静音过长：丢弃 partial，避免残留拼到下一句
        self.reset()
        return None

    def _decode_frame(self, frame_s16le: bytes) -> str | None:
        samples = np.frombuffer(frame_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        self._stream.accept_waveform(16000, samples)
        while self._spotter.is_ready(self._stream):
            self._spotter.decode_stream(self._stream)
            result = self._spotter.get_result(self._stream)
            if result:
                self._spotter.reset_stream(self._stream)
                self._vad_active = False
                self._vad_silence_frames = 0
                text = result.lower()
                logger.info(f"Exit keyword (KWS): {text}", module="ExitKWS")
                return text
        return None


# 进程内单例：连续对话多轮复用，避免反复加载 ~100MB 模型
ExitKWS = ExitKeywordSpotter()
