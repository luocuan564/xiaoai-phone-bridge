"""ASR 结果清洗与幻觉过滤。

SenseVoice 等离线模型在短噪声 / 环境底噪上常幻觉出
`the.`、`yaeh`、`yeah.` 等无意义英文碎片。本模块在送入后端前统一过滤。
"""

from __future__ import annotations

import re

from core.utils.config import ConfigManager
from core.utils.logger import logger

# SenseVoice 控制标签，如 <|zh|><|NEUTRAL|><|Speech|>
_TAG_RE = re.compile(r"<\|[^|>]*\|>")
# 仅保留有语义的字符，用于长度判断
_MEANINGFUL_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbfA-Za-z0-9]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
# 常见英文噪声幻觉（整句匹配，忽略首尾标点空白）
_HALLUCINATION_RE = re.compile(
    r"^(?:"
    r"the|a|an|yeah|yaeh|yah|yep|yes|no|uh|um|hmm|mm|mhm|ah|oh|ok|okay|"
    r"huh|ha|hey|hi|hello|bye|thanks|thank\s*you|you|me|it|to|and|of|"
    r"字幕|字幕by|谢谢观看|请不吝点赞|订阅|打赏|支持明镜|明镜与点点栏目"
    r")$",
    re.IGNORECASE,
)
# 纯标点 / 省略号
_PUNCT_ONLY_RE = re.compile(r"^[\s\W_]+$", re.UNICODE)


def normalize_asr_text(text: str) -> str:
    """去掉模型标签并压缩空白。"""
    if not text:
        return ""
    cleaned = _TAG_RE.sub("", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _core_token(text: str) -> str:
    """去掉首尾空白与常见标点，用于幻觉词匹配。"""
    return re.sub(r"^[\s\.\,\!\?\;\:\'\"。，！？、…·\-—]+|[\s\.\,\!\?\;\:\'\"。，！？、…·\-—]+$", "", text)


def is_plausible_asr_text(
    text: str,
    *,
    require_cjk: bool | None = None,
    min_chars: int | None = None,
) -> bool:
    """判断 ASR 文本是否值得送入对话后端。"""
    cfg = ConfigManager.instance()
    if require_cjk is None:
        require_cjk = bool(cfg.get_app_config("asr.require_cjk", True))
    if min_chars is None:
        min_chars = int(cfg.get_app_config("asr.min_chars", 1))

    cleaned = normalize_asr_text(text)
    if not cleaned:
        return False
    if _PUNCT_ONLY_RE.match(cleaned):
        return False

    core = _core_token(cleaned)
    if not core:
        return False
    if _HALLUCINATION_RE.match(core):
        return False
    # 允许 "the.yaeh." 这类用点拼接的碎片
    collapsed = re.sub(r"[\s\.\,。，]+", " ", core).strip()
    parts = [p for p in collapsed.split(" ") if p]
    if parts and all(_HALLUCINATION_RE.match(p) for p in parts):
        return False

    meaningful = _MEANINGFUL_RE.findall(cleaned)
    if len(meaningful) < max(1, min_chars):
        return False

    has_cjk = bool(_CJK_RE.search(cleaned))
    if require_cjk and not has_cjk:
        # 无汉字时仅拒绝短英文噪声；长英文句保留（用户可能说英文）
        max_non_cjk = int(cfg.get_app_config("asr.max_non_cjk_chars", 8))
        if len(meaningful) <= max_non_cjk:
            return False

    return True


def filter_asr_text(text: str) -> str:
    """清洗并过滤 ASR 文本；不可信时返回空串。"""
    cleaned = normalize_asr_text(text)
    if not cleaned:
        return ""
    if not is_plausible_asr_text(cleaned):
        logger.debug(
            f"丢弃可疑 ASR 结果: {cleaned!r}",
            module="ASR",
        )
        return ""
    return cleaned
