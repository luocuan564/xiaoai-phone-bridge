"""ASR provider selector."""

from core.services.audio.asr.doubao import DoubaoASR
from core.services.audio.asr.doubao_stream import DoubaoStreamASR
from core.services.audio.asr.filter import filter_asr_text
from core.services.audio.asr.sherpa import SherpaASR
from core.utils.config import ConfigManager


class _ASRService:
    """Dispatch ASR requests to local Sherpa models or Doubao cloud ASR.

    Local models (default): sense_voice / paraformer / fire_red_asr via Sherpa.
    Cloud:
      - doubao: AUC recorded-file HTTP API
      - doubao_stream: SAUC streaming WebSocket (final-text batch mode)
    """

    DOUBAO_MODEL = "doubao"
    DOUBAO_STREAM_MODEL = "doubao_stream"
    CLOUD_MODELS = frozenset({DOUBAO_MODEL, DOUBAO_STREAM_MODEL})

    def _model(self) -> str:
        model = ConfigManager.instance().get_app_config("asr.model", "sense_voice")
        return str(model).strip().lower()

    def uses_doubao(self) -> bool:
        """True only for AUC recorded-file provider (legacy name kept)."""
        return self._model() == self.DOUBAO_MODEL

    def uses_doubao_stream(self) -> bool:
        return self._model() == self.DOUBAO_STREAM_MODEL

    def uses_cloud(self) -> bool:
        return self._model() in self.CLOUD_MODELS

    def should_warmup_local_model(self) -> bool:
        """Local Sherpa warmup only when a local ASR backend is selected."""
        return not self.uses_cloud()

    def ensure_loaded(self) -> None:
        if self.should_warmup_local_model():
            SherpaASR._ensure_loaded()

    def asr(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str:
        # 过短缓冲几乎不可能是有效语句，直接跳过推理
        min_ms = int(ConfigManager.instance().get_app_config("asr.min_audio_ms", 300))
        min_bytes = max(0, int(sample_rate * 2 * min_ms / 1000))
        if not pcm_bytes or len(pcm_bytes) < min_bytes:
            return ""

        model = self._model()
        if model == self.DOUBAO_STREAM_MODEL:
            text = DoubaoStreamASR.asr(pcm_bytes, sample_rate=sample_rate)
        elif model == self.DOUBAO_MODEL:
            text = DoubaoASR.asr(pcm_bytes, sample_rate=sample_rate)
        else:
            # sense_voice / paraformer / fire_red_asr / unknown → Sherpa
            text = SherpaASR.asr(pcm_bytes, sample_rate=sample_rate)
        return filter_asr_text(text)


ASRService = _ASRService()
