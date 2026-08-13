"""Phone keyword generation unit tests (no sherpa runtime required for pure helpers)."""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def test_should_generate_keywords_phone_only():
    from core.services.audio.kws.keywords import should_generate_keywords

    env = {
        "XIAOZHI_ENABLE": "0",
        "OPENCLAW_ENABLE": "0",
        "OPENAI_ENABLE": "0",
        "PHONE_ENABLE": "1",
    }
    with patch.dict(os.environ, env, clear=False):
        ok, reason = should_generate_keywords()
    assert ok is True
    assert reason == ""


def test_should_generate_keywords_all_off():
    from core.services.audio.kws.keywords import should_generate_keywords

    env = {
        "XIAOZHI_ENABLE": "",
        "OPENCLAW_ENABLE": "",
        "OPENCLAW_ENABLED": "",
        "OPENAI_ENABLE": "",
        "PHONE_ENABLE": "",
    }
    with patch.dict(os.environ, env, clear=False):
        ok, reason = should_generate_keywords()
    assert ok is False
    assert "PHONE_ENABLE" in reason


def test_collect_exit_keywords_dedupe_and_no_interrupt():
    from core.services.audio.kws import keywords as kwmod

    config = MagicMock()
    def get_cfg(key, default=None):
        data = {
            "wakeup.keywords": ["你好小助手", "小秘书"],
            "openclaw.exit_keywords": ["退出", "停止", "再见", "退出"],
            "openai.exit_keywords": ["再见", "停止"],
            "phone.interrupt_keywords": ["打断", "停下"],
        }
        return data.get(key, default)
    config.get_app_config.side_effect = get_cfg

    result = kwmod.collect_exit_keywords(config)
    assert "打断" not in result
    assert "停下" not in result
    assert result.count("再见") == 1
    assert "退出" in result
    assert "停止" in result


def test_collect_exit_keywords_drops_wake_overlap():
    from core.services.audio.kws import keywords as kwmod

    config = MagicMock()
    def get_cfg(key, default=None):
        data = {
            "wakeup.keywords": ["再见"],  # pathological overlap
            "openclaw.exit_keywords": ["再见", "退出"],
            "openai.exit_keywords": [],
        }
        return data.get(key, default)
    config.get_app_config.side_effect = get_cfg

    result = kwmod.collect_exit_keywords(config)
    assert "再见" not in result
    assert "退出" in result
