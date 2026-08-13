"""在线音箱设备列表：合并 native DeviceHub 与 config 中的展示名。"""

from __future__ import annotations

import json
from typing import Any

import open_xiaoai_server

from core.utils.config import ConfigManager
from core.utils.logger import logger


def _speaker_catalog() -> list[dict[str, str]]:
    """config.speakers: [{id, name, sn}, ...]"""
    config = ConfigManager.instance()
    raw = config.get_app_config("speakers", []) or []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        sn = str(item.get("sn") or item.get("id") or "").strip()
        if not sn:
            continue
        out.append(
            {
                "id": str(item.get("id") or sn).strip(),
                "name": str(item.get("name") or sn).strip(),
                "sn": sn,
            }
        )
    return out


def _catalog_by_sn() -> dict[str, dict[str, str]]:
    return {e["sn"]: e for e in _speaker_catalog()}


async def list_speakers() -> dict[str, Any]:
    """
    返回:
      {
        "devices": [{id, sn, model, peer, name, online, is_default}],
        "default_id": str|None,
      }
    """
    raw = await open_xiaoai_server.list_devices()
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        payload = {"devices": [], "default_id": None}

    online = payload.get("devices") or []
    default_id = payload.get("default_id")
    by_sn = _catalog_by_sn()

    devices: list[dict[str, Any]] = []
    seen_sns: set[str] = set()
    for d in online:
        if not isinstance(d, dict):
            continue
        sn = str(d.get("sn") or d.get("id") or "")
        cat = by_sn.get(sn) or by_sn.get(str(d.get("id") or ""))
        device_id = (cat or {}).get("id") or str(d.get("id") or sn)
        name = (cat or {}).get("name") or device_id
        seen_sns.add(sn)
        devices.append(
            {
                "id": device_id,
                "sn": sn,
                "model": d.get("model") or "",
                "peer": d.get("peer") or "",
                "name": name,
                "online": True,
                "is_default": bool(d.get("is_default"))
                or default_id in (d.get("id"), device_id, sn),
            }
        )

    # 配置里有但当前离线的音箱也列出，便于 UI 灰显
    for cat in _speaker_catalog():
        if cat["sn"] in seen_sns:
            continue
        devices.append(
            {
                "id": cat["id"],
                "sn": cat["sn"],
                "model": "",
                "peer": "",
                "name": cat["name"],
                "online": False,
                "is_default": False,
            }
        )

    return {"devices": devices, "default_id": default_id}


def resolve_native_device_id(logical_id: str | None) -> str | None:
    """
    把 config 里的 id / sn / 展示用 id 解析为 native hub 当前使用的 id（通常是 sn）。
    若设备离线返回 None。
    """
    if not logical_id:
        return None
    logical_id = str(logical_id).strip()
    if not logical_id:
        return None

    # 同步路径：用已缓存的 list 不方便，async 调用方应优先用 async 版。
    # 这里做 sn/id 映射，native 侧 id 一般为 sn。
    for cat in _speaker_catalog():
        if logical_id in (cat["id"], cat["sn"], cat["name"]):
            return cat["sn"]
    return logical_id


async def resolve_online_device_id(logical_id: str | None) -> str | None:
    """解析并确认在线，返回 native device id。"""
    if not logical_id:
        return None
    info = await list_speakers()
    key = str(logical_id).strip()
    for d in info["devices"]:
        if not d.get("online"):
            continue
        if key in (d.get("id"), d.get("sn"), d.get("name")):
            # native 注册 id 优先 sn，其次 d['id']（可能是 peer: 临时 id）
            sn = d.get("sn") or ""
            return sn if sn else d.get("id")
    return None


async def set_default_speaker(logical_id: str | None) -> bool:
    if not logical_id:
        return await open_xiaoai_server.set_default_device(None)
    native_id = await resolve_online_device_id(logical_id)
    if not native_id:
        logger.warning(
            f"set_default_speaker: device not online: {logical_id}",
            module="Devices",
        )
        return False
    ok = await open_xiaoai_server.set_default_device(native_id)
    return bool(ok)


async def set_playback_speaker(logical_id: str | None) -> bool:
    """设置临时播放目标（phone 会话用）；None 清除 override。"""
    if not logical_id:
        await open_xiaoai_server.set_playback_device(None)
        return True
    native_id = await resolve_online_device_id(logical_id)
    if not native_id:
        logger.warning(
            f"set_playback_speaker: device not online: {logical_id}",
            module="Devices",
        )
        return False
    await open_xiaoai_server.set_playback_device(native_id)
    return True
