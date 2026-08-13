import re
from pathlib import Path


def init_project_context():
    """动态导入父模块"""
    import os
    import sys

    project_root = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../../..")
    )
    if project_root not in sys.path:
        sys.path.insert(0, project_root)


init_project_context()

from core.utils.config import ConfigManager
from core.utils.file import get_model_file_path
from core.utils.logger import logger


def _env_enabled(*names: str) -> bool:
    import os

    for name in names:
        val = os.environ.get(name, "")
        if val.lower() in ("1", "true", "yes", "on"):
            return True
    return False


def should_generate_keywords():
    """Return whether keyword generation should run."""
    xiaozhi_enabled = _env_enabled("XIAOZHI_ENABLE")
    openclaw_enabled = _env_enabled("OPENCLAW_ENABLE", "OPENCLAW_ENABLED")
    openai_enabled = _env_enabled("OPENAI_ENABLE")
    phone_enabled = _env_enabled("PHONE_ENABLE")

    if not any((xiaozhi_enabled, openclaw_enabled, openai_enabled, phone_enabled)):
        return (
            False,
            "XIAOZHI_ENABLE, OPENCLAW_ENABLE/OPENCLAW_ENABLED, OPENAI_ENABLE "
            "and PHONE_ENABLE are all disabled",
        )

    return True, ""


def _encode_keywords(texts: list[str], tokens: str, bpe_model: str) -> list[list[str]]:
    from sherpa_onnx import text2token

    upper = [f"{t.upper()}" for t in texts]
    return text2token(
        upper,
        tokens=tokens,
        tokens_type="cjkchar+bpe",
        bpe_model=bpe_model,
    )


def _write_keyword_file(path: str, encoded_texts: list[list[str]]) -> None:
    with open(path, "w", encoding="utf8") as f:
        for txt in encoded_texts:
            line = "".join(txt)
            if re.match(r"^[▁A-Z\s]+$", line):
                f.write(" ".join(txt) + "\n")
            else:
                f.write(" ".join(txt) + f" @{line}" + "\n")


def collect_exit_keywords(config: ConfigManager | None = None) -> list[str]:
    """合并 openclaw/openai exit_keywords，去重，排除与唤醒词交集。

    v1 不包含 phone.interrupt_keywords（仅 UI 标签）。
    """
    config = config or ConfigManager.instance()
    wake = list(config.get_app_config("wakeup.keywords", []) or [])
    wake_set = {w.strip().lower() for w in wake if w and str(w).strip()}

    exit_raw: list[str] = []
    for key in ("openclaw.exit_keywords", "openai.exit_keywords"):
        vals = config.get_app_config(key, []) or []
        if isinstance(vals, str):
            vals = [vals]
        exit_raw.extend(vals)

    # 显式不合并 interrupt_keywords（D18）
    seen: set[str] = set()
    result: list[str] = []
    dropped_overlap: list[str] = []
    for item in exit_raw:
        text = str(item).strip()
        if not text:
            continue
        low = text.lower()
        if low in wake_set or any(w in low or low in w for w in wake_set):
            # 简单子串重叠也丢弃，避免「你好」类冲突
            if low in wake_set:
                dropped_overlap.append(text)
                continue
        if low in seen:
            continue
        seen.add(low)
        result.append(text)

    if dropped_overlap:
        logger.warning(
            f"Dropped exit keywords overlapping wake set: {dropped_overlap}",
            module="KWS",
        )
    return result


def get_args():
    config = ConfigManager.instance()
    tokens_type = "cjkchar+bpe"
    tokens = get_model_file_path("tokens.txt")
    bpe_model = get_model_file_path("bpe.model")
    output = get_model_file_path("keywords.txt")
    keywords = config.get_app_config("wakeup.keywords", [])
    texts = [f"{keyword.upper()}" for keyword in keywords]
    return locals()


def generate_exit_keywords_file() -> int:
    """生成 core/models/exit_keywords.txt。"""
    config = ConfigManager.instance()
    tokens = get_model_file_path("tokens.txt")
    bpe_model = get_model_file_path("bpe.model")
    output = get_model_file_path("exit_keywords.txt")

    exit_keywords = collect_exit_keywords(config)
    if not exit_keywords:
        exit_keywords = ["退出", "停止", "再见"]
        logger.debug(
            "No exit keywords in config, using defaults",
            module="KWS",
        )

    encoded = _encode_keywords(exit_keywords, tokens, bpe_model)
    _write_keyword_file(output, encoded)
    logger.debug(
        f"Exit keyword file generated: {output} ({exit_keywords})",
        module="KWS",
    )
    return 0


def main():
    should_run, reason = should_generate_keywords()
    if not should_run:
        logger.debug(f"Keyword generation skipped: {reason}", module="KWS")
        return 0

    required_files = [
        get_model_file_path("tokens.txt"),
        get_model_file_path("bpe.model"),
    ]
    missing_files = [path for path in required_files if not Path(path).is_file()]
    if missing_files:
        logger.debug(
            "Keyword generation failed: missing model files: "
            f"{', '.join(missing_files)}",
            module="KWS",
        )
        return 1

    from sherpa_onnx import text2token  # noqa: F401 — ensure importable

    args = get_args()
    keywords = ConfigManager.instance().get_app_config("wakeup.keywords", []) or []
    if keywords:
        encoded_texts = _encode_keywords(
            list(keywords), args["tokens"], args["bpe_model"]
        )
        _write_keyword_file(args["output"], encoded_texts)
        logger.debug(f"Keyword file generated: {args['output']}", module="KWS")
    else:
        logger.debug("No wakeup.keywords configured, skip keywords.txt", module="KWS")

    try:
        generate_exit_keywords_file()
    except Exception as exc:
        logger.error(f"Exit keyword generation failed: {exc}", module="KWS")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
