"""ASR hallucination filter unit tests."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.services.audio.asr.filter import filter_asr_text, is_plausible_asr_text


def test_rejects_sensevoice_english_noise():
    garbage = [
        "the.",
        "the.yaeh.",
        "yeah",
        "yaeh",
        "uh",
        "ok.",
        "Thank you",
        "  ",
        "...",
        "。",
        "<|zh|><|NEUTRAL|><|Speech|>the.",
    ]
    for text in garbage:
        assert filter_asr_text(text) == "", f"should reject: {text!r}"
        assert not is_plausible_asr_text(text), f"should reject: {text!r}"


def test_accepts_chinese():
    good = ["今天天气怎么样", "打开客厅灯", "退出", "好的"]
    for text in good:
        assert filter_asr_text(text) == text


def test_accepts_long_english_when_no_cjk_required():
    text = "what is the weather like today in beijing"
    assert is_plausible_asr_text(text, require_cjk=False)
    # require_cjk=True 时，超过 max_non_cjk_chars 的长英文也保留
    assert is_plausible_asr_text(text, require_cjk=True)


def test_strips_tags_but_keeps_content():
    text = "<|zh|><|NEUTRAL|><|Speech|>你好世界"
    assert filter_asr_text(text) == "你好世界"
