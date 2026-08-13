"""VAD speech_frames 边界：silence 不累积、采样点计数、硬上限。"""

from unittest.mock import MagicMock, patch

from core.services.audio.vad import _VAD


def _make_vad(**overrides) -> _VAD:
    """绕过单例 __init__，构造可单测的轻量实例。"""
    vad = object.__new__(_VAD)
    vad.sample_rate = 16000
    vad.frame_size = 512
    vad.threshold = 0.35
    vad.min_speech_duration = 250  # ms → 4000 samples
    vad.min_silence_duration = 500
    vad.paused = False
    vad.thread = None
    vad.speech_count = 0
    vad.silence_count = 0
    vad.audio = None
    vad.stream = MagicMock()
    vad.silence_frames = []
    vad.speech_frames = []
    vad.target = "speech"
    for key, value in overrides.items():
        setattr(vad, key, value)
    return vad


def _frame(n_samples: int = 512) -> bytes:
    return b"\x00\x01" * n_samples


def test_silence_target_does_not_accumulate_speech_frames():
    vad = _make_vad(target="silence")
    frame = _frame()

    for _ in range(50):
        vad._handle_speech_frame(frame)

    assert vad.speech_frames == []
    assert vad.speech_count == 50 * 512  # 按采样点累计


def test_speech_trigger_uses_sample_count_not_bytes():
    """旧 bug：len(frames) 当采样点，实际 ~125ms 就触发；修后应按 250ms。"""
    fired = []

    def on_speech(buf: bytes):
        fired.append(buf)

    vad = _make_vad(target="speech", min_speech_duration=250)
    frame = _frame(512)  # 32ms

    with patch("core.services.audio.vad.EventManager") as em:
        em.on_speech = on_speech
        # 3 帧 = 96ms < 250ms，不应触发
        for _ in range(3):
            vad._handle_speech_frame(frame)
        assert fired == []
        assert len(vad.speech_frames) == 3 * 1024

        # 再 5 帧 → 共 8 帧 = 256ms > 250ms
        for _ in range(5):
            if vad.paused:
                break
            vad._handle_speech_frame(frame)

    assert len(fired) == 1
    assert len(fired[0]) == 8 * 1024
    assert vad.speech_frames == []  # pause 清空


def test_speech_frames_hard_cap_force_pause():
    vad = _make_vad(target="speech", min_speech_duration=60_000)  # 极高，难触发
    # 直接塞满超过 10s
    max_bytes = vad._max_speech_bytes()
    vad.speech_frames = [0] * (max_bytes + 100)
    vad.speech_count = 1

    vad._handle_speech_frame(_frame(1))

    assert vad.paused is True
    assert vad.speech_frames == []


def test_no_per_frame_bytes_copy_before_trigger():
    """触发前 speech_frames 只 extend，不因每帧 bytes() 产生副作用（用长度断言）。"""
    vad = _make_vad(target="speech", min_speech_duration=250)
    frame = _frame(512)
    for _ in range(4):  # 128ms < 250ms
        vad._handle_speech_frame(frame)
    assert len(vad.speech_frames) == 4 * 1024
    assert vad.paused is False
