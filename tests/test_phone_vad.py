"""PhoneVAD framing tests with a fake Silero."""

import asyncio
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.phone.protocol import SILERO_FRAME_BYTES, SILERO_FRAME_SAMPLES
from core.phone.vad import PhoneVAD


class FakeSilero:
    def __init__(self, probs=None, always=0.9):
        self.always = always
        self.probs = list(probs) if probs is not None else None
        self.idx = 0
        self.resets = 0

    def prob(self, frames_512_s16le, sample_rate=16000):
        assert len(frames_512_s16le) == SILERO_FRAME_BYTES
        if self.probs is None:
            return self.always
        if self.idx >= len(self.probs):
            return self.probs[-1]
        p = self.probs[self.idx]
        self.idx += 1
        return p

    def reset(self):
        self.resets += 1


def _pcm_frames(n_frames: int, amp: int = 1000) -> bytes:
    samples = np.full(n_frames * SILERO_FRAME_SAMPLES, amp, dtype=np.int16)
    return samples.tobytes()


def _make_vad(silero, **overrides) -> PhoneVAD:
    vad = PhoneVAD(silero=silero)  # type: ignore[arg-type]
    # 测试里绕过 config，固定可预期的参数
    vad.threshold = overrides.get("threshold", 0.35)
    vad.min_speech_duration = overrides.get("min_speech_duration", 400)
    vad.min_silence_duration = overrides.get("min_silence_duration", 320)  # 10 frames
    vad.min_speech_onset_ms = overrides.get("min_speech_onset_ms", 96)
    vad.set_enabled(True)
    return vad


def _pump(loop: asyncio.AbstractEventLoop) -> None:
    """冲刷 call_soon_threadsafe 投递的回调。"""
    loop.run_until_complete(asyncio.sleep(0))


def test_feed_pcm_reframes_and_scores():
    silero = FakeSilero(always=0.9)
    vad = _make_vad(silero)
    # 1.5 frames worth
    pcm = _pcm_frames(1) + _pcm_frames(1)[: SILERO_FRAME_BYTES // 2]
    scored = vad.feed_pcm(pcm)
    assert len(scored) == 1
    # remainder should hold half frame; next half completes
    scored2 = vad.feed_pcm(_pcm_frames(1)[: SILERO_FRAME_BYTES // 2])
    assert len(scored2) == 1


def test_reset_clears_and_resets_silero():
    silero = FakeSilero(always=0.1)
    vad = _make_vad(silero)
    vad.feed_pcm(_pcm_frames(3))
    vad.reset()
    assert silero.resets >= 1


def test_muted_drops_audio():
    silero = FakeSilero(always=0.9)
    vad = _make_vad(silero)
    vad.set_muted(True)
    scored = vad.feed_pcm(_pcm_frames(4))
    assert scored == []


def test_single_frame_noise_does_not_start_speech():
    """单帧高概率噪声不应进入 in_speech（onset 未满）。"""
    silero = FakeSilero(probs=[0.9, 0.0, 0.0, 0.0])
    vad = _make_vad(silero, min_speech_onset_ms=96)
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    vad.bind_loop(loop)
    vad._speech_future = fut

    # 1 speech + 若干 silence：onset 需要约 3 帧，单帧应被丢弃
    vad.feed_pcm(_pcm_frames(1))  # speech
    vad.feed_pcm(_pcm_frames(12))  # silence
    _pump(loop)
    assert not fut.done()
    assert vad._in_speech is False
    loop.close()


def test_short_blip_discarded_after_silence():
    """onset 通过但真实语音不足 min_speech_duration 时丢弃，不 resolve。"""
    # 3 帧 onset (~96ms) + 2 帧 speech = ~160ms < 400ms，再跟静音
    n_speech = 5
    n_silence = 12  # > min_silence 320ms
    probs = [0.9] * n_speech + [0.0] * n_silence
    silero = FakeSilero(probs=probs)
    vad = _make_vad(
        silero,
        min_speech_duration=400,
        min_silence_duration=320,
        min_speech_onset_ms=96,
    )
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    vad.bind_loop(loop)
    vad._speech_future = fut

    vad.feed_pcm(_pcm_frames(n_speech + n_silence))
    _pump(loop)
    assert not fut.done()
    assert vad._in_speech is False
    loop.close()


def test_valid_utterance_resolves():
    """足够长的真实语音 + 尾静音应 resolve。"""
    # 400ms @16k mono s16 ≈ 12800 bytes ≈ 12.5 frames；取 14 帧语音
    n_speech = 14
    n_silence = 12
    probs = [0.9] * n_speech + [0.0] * n_silence
    silero = FakeSilero(probs=probs)
    vad = _make_vad(
        silero,
        min_speech_duration=400,
        min_silence_duration=320,
        min_speech_onset_ms=96,
    )
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    vad.bind_loop(loop)
    vad._speech_future = fut

    vad.feed_pcm(_pcm_frames(n_speech + n_silence))
    _pump(loop)
    assert fut.done()
    utterance = fut.result()
    assert utterance is not None
    assert len(utterance) >= n_speech * SILERO_FRAME_BYTES
    loop.close()
