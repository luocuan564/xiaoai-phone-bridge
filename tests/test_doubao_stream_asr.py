"""Unit tests for Doubao SAUC stream ASR (no network)."""

from __future__ import annotations

import gzip
import json
import struct
from unittest.mock import patch

from core.services.audio.asr.doubao_stream import (
    _MSG_ERROR_SERVER,
    _MSG_FULL_SERVER,
    _DoubaoStreamASR,
    build_audio_only_request,
    build_full_client_request,
    extract_text,
    is_nostream_ws_url,
    parse_server_frame,
)
from core.services.audio.asr.service import _ASRService


def test_is_nostream_ws_url():
    assert is_nostream_ws_url(
        "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
    )
    assert not is_nostream_ws_url(
        "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
    )


def test_build_full_client_request_roundtrip_payload():
    payload = {
        "user": {"uid": "test"},
        "audio": {"format": "pcm", "rate": 16000},
        "request": {"model_name": "bigmodel"},
    }
    frame = build_full_client_request(1, payload)
    assert frame[0] >> 4 == 0b0001  # version
    assert frame[1] >> 4 == 0b0001  # full client
    seq = struct.unpack(">i", frame[4:8])[0]
    size = struct.unpack(">I", frame[8:12])[0]
    assert seq == 1
    body = gzip.decompress(frame[12 : 12 + size])
    assert json.loads(body.decode("utf-8")) == payload


def test_build_audio_only_last_packet_uses_negative_seq():
    frame = build_audio_only_request(3, b"\x00\x01", is_last=True)
    assert frame[1] >> 4 == 0b0010  # audio only
    seq = struct.unpack(">i", frame[4:8])[0]
    assert seq == -3
    size = struct.unpack(">I", frame[8:12])[0]
    assert gzip.decompress(frame[12 : 12 + size]) == b"\x00\x01"


def test_parse_server_full_response_and_extract_text():
    result_obj = {"result": {"text": " 你好世界 "}}
    compressed = gzip.compress(
        json.dumps(result_obj, ensure_ascii=False).encode("utf-8")
    )
    header = bytes(
        [
            (0b0001 << 4) | 0b0001,
            (0b1001 << 4) | 0b0011,  # full server + last + seq
            (0b0001 << 4) | 0b0001,  # json + gzip
            0x00,
        ]
    )
    frame = (
        header
        + struct.pack(">i", -1)
        + struct.pack(">I", len(compressed))
        + compressed
    )
    parsed = parse_server_frame(frame)
    assert parsed["message_type"] == _MSG_FULL_SERVER
    assert parsed["is_last"] is True
    assert extract_text(parsed["payload"]) == "你好世界"


def test_parse_server_error_frame():
    detail = gzip.compress(json.dumps({"message": "bad"}).encode("utf-8"))
    header = bytes(
        [
            (0b0001 << 4) | 0b0001,
            (0b1111 << 4) | 0b0000,
            (0b0001 << 4) | 0b0001,
            0x00,
        ]
    )
    frame = (
        header
        + struct.pack(">i", 45000001)
        + struct.pack(">I", len(detail))
        + detail
    )
    parsed = parse_server_frame(frame)
    assert parsed["message_type"] == _MSG_ERROR_SERVER
    assert parsed["error_code"] == 45000001
    assert parsed["error"]["message"] == "bad"


def test_extract_text_list_result():
    assert extract_text({"result": [{"text": "你"}, {"text": "好"}]}) == "你好"
    assert extract_text({"result": {}}) == ""
    assert extract_text(None) == ""


def test_asr_service_routes_local_by_default():
    service = _ASRService()
    pcm = b"\x00\x00" * 16000  # 1s silence-ish

    with patch.object(service, "_model", return_value="sense_voice"):
        with patch(
            "core.services.audio.asr.service.SherpaASR.asr",
            return_value="本地结果",
        ) as local_asr:
            with patch(
                "core.services.audio.asr.service.DoubaoStreamASR.asr"
            ) as stream_asr:
                with patch(
                    "core.services.audio.asr.service.DoubaoASR.asr"
                ) as auc_asr:
                    with patch(
                        "core.services.audio.asr.service.filter_asr_text",
                        side_effect=lambda t: t,
                    ):
                        text = service.asr(pcm, 16000)

    assert text == "本地结果"
    local_asr.assert_called_once()
    stream_asr.assert_not_called()
    auc_asr.assert_not_called()


def test_asr_service_routes_doubao_stream_without_local():
    service = _ASRService()
    pcm = b"\x00\x00" * 16000

    with patch.object(service, "_model", return_value="doubao_stream"):
        with patch(
            "core.services.audio.asr.service.DoubaoStreamASR.asr",
            return_value="云端结果",
        ) as stream_asr:
            with patch(
                "core.services.audio.asr.service.SherpaASR.asr"
            ) as local_asr:
                with patch(
                    "core.services.audio.asr.service.filter_asr_text",
                    side_effect=lambda t: t,
                ):
                    text = service.asr(pcm, 16000)

    assert text == "云端结果"
    stream_asr.assert_called_once()
    local_asr.assert_not_called()


def test_should_warmup_local_only_for_local_models():
    service = _ASRService()
    with patch.object(service, "_model", return_value="sense_voice"):
        assert service.should_warmup_local_model() is True
    with patch.object(service, "_model", return_value="doubao"):
        assert service.should_warmup_local_model() is False
    with patch.object(service, "_model", return_value="doubao_stream"):
        assert service.should_warmup_local_model() is False


def test_doubao_stream_rejects_non_16k():
    client = _DoubaoStreamASR()
    assert client.asr(b"\x00\x00" * 1000, sample_rate=8000) == ""


def test_doubao_stream_missing_credentials_returns_empty():
    client = _DoubaoStreamASR()
    with patch.object(
        client,
        "_cfg",
        side_effect=lambda key, default=None: {
            "app_key": "",
            "access_key": "x",
            "resource_id": "volc.seedasr.sauc.duration",
            "ws_url": client.DEFAULT_WS_URL,
        }.get(key, default),
    ):
        assert client.asr(b"\x00\x00" * 16000) == ""
