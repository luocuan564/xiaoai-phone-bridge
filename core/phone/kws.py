"""PhoneKWS：两层关键词识别（wake / exit），VAD 门控喂入。"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import numpy as np
import sherpa_onnx

from core.phone.protocol import LayerMode
from core.utils.config import ConfigManager
from core.utils.file import get_model_file_path
from core.utils.logger import logger


DetectCallback = Callable[[str, str], None]  # (text, layer)


class PhoneKWS:
    """服务端两层 KeywordSpotter。

    sherpa KeywordSpotter 在构造时绑定 keywords_file，无法单模型双词表共享。
    因此预加载 wake / exit 两个实例，set_mode 仅切换活跃流（低延迟）。
    内存代价：~230MB 权重，见设计 D2。
    """

    # 512 samples @ 16kHz = 32ms/frame（与音箱 KWS 一致）
    FRAME_DURATION_MS = 32.0

    def __init__(self):
        self.mode = LayerMode.WAKE
        self._wake_spotter: sherpa_onnx.KeywordSpotter | None = None
        self._exit_spotter: sherpa_onnx.KeywordSpotter | None = None
        self._wake_stream = None
        self._exit_stream = None
        self._active_spotter = None
        self._active_stream = None
        self._on_detect: DetectCallback | None = None
        self._started = False
        self.vad_threshold = 0.15
        # 与音箱 KWS 相同：语音结束后继续喂一段静音，让 Sherpa 收尾确认关键词
        self._vad_active = False
        self._vad_silence_frames = 0
        self._vad_min_silence_frames = 15  # ~480ms

    def set_detect_callback(self, cb: DetectCallback | None) -> None:
        self._on_detect = cb

    def stop(self) -> None:
        """断开时显式释放两层 KeywordSpotter 及其 stream。

        Sherpa/ONNX 原生对象体积很大（约 230MB），不能只依赖引用计数
        的隐式回收：这里主动断开回调并清空所有原生引用，便于后续
        gc/malloc_trim 把内存归还系统。
        """
        self._on_detect = None
        if (
            not self._started
            and self._wake_spotter is None
            and self._exit_spotter is None
        ):
            return
        self._wake_stream = None
        self._exit_stream = None
        self._active_stream = None
        self._active_spotter = None
        self._wake_spotter = None
        self._exit_spotter = None
        self._vad_active = False
        self._vad_silence_frames = 0
        self._started = False
        logger.info("PhoneKWS stopped (spotters released)", module="PhoneKWS")

    def start(self) -> None:
        if self._started:
            return
        config = ConfigManager.instance()
        wake_score = float(config.get_app_config("kws.keywords_score", 2.0))
        wake_th = float(config.get_app_config("kws.keywords_threshold", 0.2))
        exit_score = float(
            config.get_app_config("phone.exit_keywords_score", wake_score)
        )
        exit_th = float(
            config.get_app_config("phone.exit_keywords_threshold", wake_th)
        )
        # KWS 门控阈值独立于对话 VAD：门控可略低以免漏喂关键词，
        # 对话端点检测用更高的 vad.threshold 抑制底噪误触发。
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
        wake_file = get_model_file_path("keywords.txt")
        exit_file = get_model_file_path("exit_keywords.txt")

        for path in (tokens, encoder, decoder, joiner, wake_file):
            if not Path(path).is_file():
                raise FileNotFoundError(f"PhoneKWS missing model file: {path}")

        if not Path(exit_file).is_file():
            logger.warning(
                f"exit_keywords.txt missing ({exit_file}), generating empty fallback",
                module="PhoneKWS",
            )
            # 最小可加载占位：若无退出词文件，用 wake 词表副本会破坏两层隔离
            # 写入极低概率占位词
            Path(exit_file).write_text("再 见 @再见\n", encoding="utf-8")

        common = dict(
            tokens=tokens,
            encoder=encoder,
            decoder=decoder,
            joiner=joiner,
            provider="cpu",
            num_threads=1,
            max_active_paths=8,
            num_trailing_blanks=0,
        )
        self._wake_spotter = sherpa_onnx.KeywordSpotter(
            keywords_file=wake_file,
            keywords_score=wake_score,
            keywords_threshold=wake_th,
            **common,
        )
        self._exit_spotter = sherpa_onnx.KeywordSpotter(
            keywords_file=exit_file,
            keywords_score=exit_score,
            keywords_threshold=exit_th,
            **common,
        )
        self._wake_stream = self._wake_spotter.create_stream()
        self._exit_stream = self._exit_spotter.create_stream()
        self.set_mode(LayerMode.WAKE)
        self._started = True
        logger.info(
            f"PhoneKWS started (dual spotter, wake={wake_file}, exit={exit_file})",
            module="PhoneKWS",
        )

    def set_mode(self, mode: LayerMode | str) -> None:
        mode = LayerMode(mode) if not isinstance(mode, LayerMode) else mode
        self.mode = mode
        self._vad_active = False
        self._vad_silence_frames = 0
        if mode == LayerMode.WAKE:
            if self._wake_spotter:
                self._wake_stream = self._wake_spotter.create_stream()
            self._active_spotter = self._wake_spotter
            self._active_stream = self._wake_stream
        else:
            if self._exit_spotter:
                self._exit_stream = self._exit_spotter.create_stream()
            self._active_spotter = self._exit_spotter
            self._active_stream = self._exit_stream
        logger.debug(f"PhoneKWS mode={mode.value}", module="PhoneKWS")

    def reset(self) -> None:
        """重置当前层 stream，不换层。"""
        self._vad_active = False
        self._vad_silence_frames = 0
        if not self._active_spotter:
            return
        self._active_stream = self._active_spotter.create_stream()
        if self.mode == LayerMode.WAKE:
            self._wake_stream = self._active_stream
        else:
            self._exit_stream = self._active_stream

    def feed_frame(self, frame_s16le: bytes, speech_prob: float | None) -> str | None:
        """VAD 门控喂入一帧 512-sample PCM。命中返回小写文本。

        对齐音箱 KWS：
        - 有语音时喂入并激活窗口
        - 激活后短暂静音（默认 ~480ms）仍继续喂入，让 KeywordSpotter 收尾
        - 静音过长则 reset，避免半截音残留到下一句
        """
        if not self._started or not self._active_spotter or not self._active_stream:
            return None

        is_speech = speech_prob is None or speech_prob >= self.vad_threshold
        if is_speech:
            if not self._vad_active:
                self._vad_active = True
                logger.debug("检测到语音，开始 PhoneKWS 检测", module="PhoneKWS")
            self._vad_silence_frames = 0
            return self._decode_frame(frame_s16le)

        # 静音
        if not self._vad_active:
            return None

        self._vad_silence_frames += 1
        if self._vad_silence_frames <= self._vad_min_silence_frames:
            # 尾随静音：关键收尾，说完「你好小助手」即可触发，无需再「嘿」
            return self._decode_frame(frame_s16le)

        # 静音过长：丢弃 partial
        logger.debug(
            f"持续静音超过阈值，重置 PhoneKWS stream "
            f"(silence_frames={self._vad_silence_frames})",
            module="PhoneKWS",
        )
        self.reset()
        return None

    def _decode_frame(self, frame_s16le: bytes) -> str | None:
        samples = np.frombuffer(frame_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        self._active_stream.accept_waveform(16000, samples)
        while self._active_spotter.is_ready(self._active_stream):
            self._active_spotter.decode_stream(self._active_stream)
            result = self._active_spotter.get_result(self._active_stream)
            if result:
                self._active_spotter.reset_stream(self._active_stream)
                self._vad_active = False
                self._vad_silence_frames = 0
                text = result.lower()
                layer = self.mode.value
                logger.info(f"KWS detect layer={layer} text={text}", module="PhoneKWS")
                if self._on_detect:
                    try:
                        self._on_detect(text, layer)
                    except Exception as exc:
                        logger.error(f"on_detect error: {exc}", module="PhoneKWS")
                return text
        return None
