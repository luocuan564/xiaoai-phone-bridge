"""Doubao SAUC streaming ASR 2.0 provider (batch final-text mode).

Plan A: collect a full utterance (PCM) first, then stream it to Volcengine
SAUC WebSocket in ~200ms chunks and return the final text.

This is a separate product line from the AUC recorded-file client in
``doubao.py``. Resource IDs must be ``volc.seedasr.sauc.*`` / ``volc.bigasr.sauc.*``,
not ``volc.*.auc*``.
"""

from __future__ import annotations

import gzip
import json
import struct
import time
import uuid
from typing import Any

from core.utils.logger import logger

# ---- binary protocol constants (Volcengine SAUC v3) ----
_VERSION = 0b0001
_HEADER_SIZE = 0b0001  # 1 * 4 bytes

_MSG_FULL_CLIENT = 0b0001
_MSG_AUDIO_ONLY = 0b0010
_MSG_FULL_SERVER = 0b1001
_MSG_ERROR_SERVER = 0b1111

_FLAG_POS_SEQ = 0b0001
_FLAG_NEG_WITH_SEQ = 0b0011

_SERIAL_NONE = 0b0000
_SERIAL_JSON = 0b0001

_COMPRESS_NONE = 0b0000
_COMPRESS_GZIP = 0b0001


def _build_header(
    message_type: int,
    flags: int,
    serialization: int,
    compression: int,
) -> bytes:
    return bytes(
        [
            (_VERSION << 4) | _HEADER_SIZE,
            (message_type << 4) | flags,
            (serialization << 4) | compression,
            0x00,
        ]
    )


def build_full_client_request(seq: int, payload_obj: dict[str, Any]) -> bytes:
    """Build a gzip+JSON full client request frame."""
    payload = gzip.compress(
        json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
    )
    header = _build_header(
        _MSG_FULL_CLIENT, _FLAG_POS_SEQ, _SERIAL_JSON, _COMPRESS_GZIP
    )
    return header + struct.pack(">i", seq) + struct.pack(">I", len(payload)) + payload


def build_audio_only_request(seq: int, audio_chunk: bytes, is_last: bool) -> bytes:
    """Build a gzip audio-only frame; last packet uses negative sequence."""
    flags = _FLAG_NEG_WITH_SEQ if is_last else _FLAG_POS_SEQ
    actual_seq = -seq if is_last else seq
    payload = gzip.compress(audio_chunk)
    header = _build_header(
        _MSG_AUDIO_ONLY, flags, _SERIAL_NONE, _COMPRESS_GZIP
    )
    return (
        header
        + struct.pack(">i", actual_seq)
        + struct.pack(">I", len(payload))
        + payload
    )


def _decode_payload(
    serialization: int, compression: int, payload: bytes
) -> Any:
    data = payload
    if compression == _COMPRESS_GZIP and data:
        data = gzip.decompress(data)
    if serialization == _SERIAL_JSON and data:
        return json.loads(data.decode("utf-8"))
    return data


def parse_server_frame(
    frame: bytes, *, decode_full_payload: bool = True
) -> dict[str, Any]:
    """Parse a SAUC server binary frame into a plain dict."""
    if len(frame) < 4:
        raise ValueError("Invalid frame: header too short")

    header_size = frame[0] & 0x0F
    message_type = frame[1] >> 4
    flags = frame[1] & 0x0F
    serialization = frame[2] >> 4
    compression = frame[2] & 0x0F
    offset = header_size * 4

    sequence: int | None = None
    is_last = False
    if flags & 0x01:
        if offset + 4 > len(frame):
            raise ValueError("Invalid frame: missing sequence")
        sequence = struct.unpack(">i", frame[offset : offset + 4])[0]
        offset += 4
    if flags & 0x02:
        is_last = True

    if message_type == _MSG_FULL_SERVER:
        if offset + 4 > len(frame):
            raise ValueError("Invalid frame: missing payload size")
        payload_size = struct.unpack(">I", frame[offset : offset + 4])[0]
        offset += 4
        payload = frame[offset : offset + payload_size]
        decoded = (
            _decode_payload(serialization, compression, payload)
            if decode_full_payload
            else None
        )
        return {
            "message_type": message_type,
            "sequence": sequence,
            "is_last": is_last,
            "payload": decoded,
        }

    if message_type == _MSG_ERROR_SERVER:
        if offset + 8 > len(frame):
            raise ValueError("Invalid frame: truncated error frame")
        error_code = struct.unpack(">i", frame[offset : offset + 4])[0]
        offset += 4
        payload_size = struct.unpack(">I", frame[offset : offset + 4])[0]
        offset += 4
        payload = frame[offset : offset + payload_size]
        try:
            detail = _decode_payload(serialization, compression, payload)
        except Exception:
            detail = payload.decode("utf-8", errors="replace")
        return {
            "message_type": message_type,
            "sequence": sequence,
            "is_last": is_last,
            "error_code": error_code,
            "error": detail,
            "payload": None,
        }

    return {
        "message_type": message_type,
        "sequence": sequence,
        "is_last": is_last,
        "payload": None,
    }


def extract_text(payload: Any) -> str:
    """Extract recognition text from a full server response payload."""
    if not isinstance(payload, dict):
        return ""
    result = payload.get("result")
    if isinstance(result, dict):
        text = result.get("text")
        if isinstance(text, str):
            return text.strip()
    if isinstance(result, list):
        return "".join(
            item.get("text", "")
            for item in result
            if isinstance(item, dict)
        ).strip()
    return ""


def is_nostream_ws_url(ws_url: str) -> bool:
    return "/bigmodel_nostream" in str(ws_url or "").lower()


class _DoubaoStreamASR:
    """Volcengine Doubao SAUC streaming ASR client (final-text batch mode)."""

    DEFAULT_WS_URL = (
        "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
    )
    DEFAULT_RESOURCE_ID = "volc.seedasr.sauc.duration"

    def _cfg(self, key: str, default: Any = None) -> Any:
        from core.utils.config import ConfigManager

        return ConfigManager.instance().get_app_config(
            f"asr.doubao_stream.{key}", default
        )

    def _float_cfg(self, key: str, default: float) -> float:
        try:
            return float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _int_cfg(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _bool_cfg(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _credentials(self) -> tuple[str, str, str, str]:
        app_key = str(self._cfg("app_key", "")).strip()
        access_key = str(self._cfg("access_key", "")).strip()
        resource_id = str(
            self._cfg("resource_id", self.DEFAULT_RESOURCE_ID)
        ).strip()
        ws_url = str(self._cfg("ws_url", self.DEFAULT_WS_URL)).strip()

        if not app_key:
            raise ValueError("Missing asr.doubao_stream.app_key")
        if not access_key:
            raise ValueError("Missing asr.doubao_stream.access_key")
        if not resource_id:
            raise ValueError("Missing asr.doubao_stream.resource_id")
        if not ws_url:
            raise ValueError("Missing asr.doubao_stream.ws_url")
        return app_key, access_key, resource_id, ws_url

    def _build_full_payload(
        self, sample_rate: int, language: str, ws_url: str
    ) -> dict[str, Any]:
        audio: dict[str, Any] = {
            "format": "pcm",
            "codec": "raw",
            "rate": sample_rate,
            "bits": 16,
            "channel": 1,
        }
        # language is only valid on bigmodel_nostream endpoints
        if language and is_nostream_ws_url(ws_url):
            audio["language"] = language
        elif language and not is_nostream_ws_url(ws_url):
            logger.asr_event(
                "Ignore language for non-nostream endpoint",
                f"ws_url={ws_url}",
            )

        model_name = str(self._cfg("model_name", "bigmodel") or "bigmodel")
        return {
            "user": {"uid": str(self._cfg("uid", "xiaoai-phone-bridge"))},
            "audio": audio,
            "request": {
                "model_name": model_name,
                "enable_itn": self._bool_cfg("enable_itn", True),
                "enable_punc": self._bool_cfg("enable_punc", True),
                "enable_ddc": self._bool_cfg("enable_ddc", False),
                "show_utterances": self._bool_cfg("show_utterances", False),
                "result_type": str(self._cfg("result_type", "full") or "full"),
            },
        }

    def asr(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str:
        if not pcm_bytes:
            return ""
        if sample_rate != 16000:
            logger.warning(
                f"Doubao stream ASR only supports 16000 Hz, got {sample_rate}",
                module="ASR",
            )
            return ""
        try:
            return self._recognize(pcm_bytes, sample_rate)
        except ValueError as exc:
            # configuration errors
            logger.error(f"Doubao stream ASR config error: {exc}", module="ASR")
            return ""
        except Exception as exc:
            logger.error(
                f"Doubao stream ASR failed: {type(exc).__name__}: {exc}",
                module="ASR",
            )
            return ""

    def _recognize(self, pcm_bytes: bytes, sample_rate: int) -> str:
        from websockets.sync.client import connect

        app_key, access_key, resource_id, ws_url = self._credentials()
        connect_id = str(uuid.uuid4())
        connect_timeout = self._float_cfg("connect_timeout", 15)
        request_timeout = self._float_cfg("request_timeout", 30)
        segment_ms = max(100, self._int_cfg("segment_duration_ms", 200))
        send_interval_ms = max(0, self._int_cfg("send_interval_ms", 0))
        language = str(self._cfg("language", "") or "").strip()

        headers = {
            "X-Api-App-Key": app_key,
            "X-Api-Access-Key": access_key,
            "X-Api-Resource-Id": resource_id,
            "X-Api-Connect-Id": connect_id,
        }

        started = time.monotonic()
        final_text = ""
        logid = ""
        packet_count = 0

        logger.asr_event(
            "Doubao stream ASR start",
            f"connect_id={connect_id}, bytes={len(pcm_bytes)}, "
            f"resource={resource_id}",
        )

        # compression=None: avoid WS-level deflate on already-gzipped payloads
        with connect(
            ws_url,
            additional_headers=headers,
            open_timeout=connect_timeout,
            close_timeout=5,
            max_size=8 * 1024 * 1024,
            compression=None,
        ) as ws:
            try:
                response = getattr(ws, "response", None)
                if response is not None and getattr(response, "headers", None):
                    logid = str(
                        response.headers.get("X-Tt-Logid")
                        or response.headers.get("x-tt-logid")
                        or ""
                    )
            except Exception:
                logid = ""

            if logid:
                logger.asr_event(
                    "Doubao stream ASR connected",
                    f"connect_id={connect_id}, logid={logid}",
                )

            seq = 1
            full_payload = self._build_full_payload(sample_rate, language, ws_url)
            ws.send(build_full_client_request(seq, full_payload))
            seq += 1

            bytes_per_ms = sample_rate * 2 / 1000.0
            segment_size = max(1, int(bytes_per_ms * segment_ms))
            offset = 0
            total = len(pcm_bytes)

            if total == 0:
                ws.send(build_audio_only_request(seq, b"", True))
                packet_count = 1
            else:
                while offset < total:
                    end = min(offset + segment_size, total)
                    is_last = end >= total
                    chunk = pcm_bytes[offset:end]
                    ws.send(build_audio_only_request(seq, chunk, is_last))
                    packet_count += 1
                    if not is_last:
                        seq += 1
                    offset = end
                    if send_interval_ms > 0 and not is_last:
                        time.sleep(send_interval_ms / 1000.0)

            deadline = started + request_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Doubao stream ASR timed out after {request_timeout}s, "
                        f"connect_id={connect_id}, logid={logid}"
                    )
                try:
                    message = ws.recv(timeout=remaining)
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"Doubao stream ASR timed out after {request_timeout}s, "
                        f"connect_id={connect_id}, logid={logid}"
                    ) from exc

                if isinstance(message, str):
                    frame = message.encode("utf-8")
                else:
                    frame = bytes(message)

                parsed = parse_server_frame(frame, decode_full_payload=True)
                if parsed["message_type"] == _MSG_ERROR_SERVER:
                    raise RuntimeError(
                        f"Doubao stream ASR error: code={parsed.get('error_code')}, "
                        f"detail={parsed.get('error')}, "
                        f"connect_id={connect_id}, logid={logid}"
                    )

                text = extract_text(parsed.get("payload"))
                if text:
                    final_text = text

                if parsed.get("is_last"):
                    break

        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.asr_event(
            "Doubao stream ASR done",
            f"connect_id={connect_id}, logid={logid}, "
            f"packets={packet_count}, elapsed_ms={elapsed_ms}, "
            f"text_len={len(final_text)}",
        )
        if final_text:
            logger.debug(f"[ASR] Doubao stream recognized: {final_text}", module="ASR")
        return final_text


DoubaoStreamASR = _DoubaoStreamASR()
