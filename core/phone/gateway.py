"""PhoneGateway：单端口 HTTPS 静态资源 + WSS /ws。"""

from __future__ import annotations

import asyncio
import os
import shutil
import ssl
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from core.phone.protocol import ERROR_BUSY, MSG_ERROR
from core.phone.session import PhoneSession
from core.phone.tls_util import ensure_self_signed_cert
from core.utils.config import ConfigManager
from core.utils.logger import logger

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "phone"


class PhoneGateway:
    """手机 Web 网关（MainApp 内嵌）。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8767,
        *,
        tls_cert: str = "",
        tls_key: str = "",
        path_ws: str = "/ws",
        max_sessions: int = 1,
    ):
        self.host = host
        self.port = port
        self.path_ws = path_ws
        self.max_sessions = max_sessions
        self.tls_cert = tls_cert
        self.tls_key = tls_key

        self.app = web.Application()
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None
        self._session: PhoneSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self.app.router.add_get("/", self._handle_index)
        self.app.router.add_get("/index.html", self._handle_index)
        # 经典简洁 UI（备份，供前端切换入口使用）
        self.app.router.add_get("/legacy.html", self._handle_legacy)
        self.app.router.add_get("/classic", self._handle_legacy)
        # PWA：manifest + service worker（需根路径 scope=/）
        self.app.router.add_get("/manifest.webmanifest", self._handle_manifest)
        self.app.router.add_get("/sw.js", self._handle_sw)
        # CA 证书下载：手机安装信任锚（去地址栏红叉）用
        self.app.router.add_get("/ca.crt", self._handle_ca_cert)
        self.app.router.add_get("/api/speakers", self._handle_speakers)
        self.app.router.add_get(self.path_ws, self._handle_ws)
        # 静态资源：/static/nekomomo/* /static/icons/* 等
        if _ASSETS_DIR.is_dir():
            self.app.router.add_static(
                "/static/",
                path=str(_ASSETS_DIR),
                show_index=False,
            )

    @classmethod
    def from_config(cls) -> "PhoneGateway":
        config = ConfigManager.instance()
        phone = config.get_app_config("phone", {}) or {}
        host = phone.get("host") or os.environ.get("PHONE_HOST", "0.0.0.0")
        port = int(phone.get("port") or os.environ.get("PHONE_PORT", 8767))
        cert = phone.get("tls_cert") or os.environ.get("PHONE_TLS_CERT", "")
        key = phone.get("tls_key") or os.environ.get("PHONE_TLS_KEY", "")
        if not cert or not key:
            project_root = Path(__file__).resolve().parent.parent.parent
            default_dir = project_root / "app" / "phone-tls"
            # 旧版本证书放在 ~/.cache，可能被系统/手动清理导致重启重签、
            # 手机端已安装的 CA 失效。迁移到项目目录持久保存。
            legacy_dir = Path.home() / ".cache" / "open-xiaoai-bridge" / "phone-tls"
            cert = cert or str(default_dir / "cert.pem")
            key = key or str(default_dir / "key.pem")
            cert_p, key_p = Path(cert), Path(key)
            if (not cert_p.exists() or not key_p.exists()) and legacy_dir.is_dir():
                try:
                    default_dir.mkdir(parents=True, exist_ok=True)
                    if not cert_p.exists() and (legacy_dir / "cert.pem").is_file():
                        shutil.copy2(legacy_dir / "cert.pem", cert_p)
                    if not key_p.exists() and (legacy_dir / "key.pem").is_file():
                        shutil.copy2(legacy_dir / "key.pem", key_p)
                    logger.info(
                        f"Migrated phone TLS cert to {default_dir}",
                        module="PhoneGateway",
                    )
                except Exception as exc:
                    logger.warning(
                        f"Migrate phone TLS cert failed: {exc}",
                        module="PhoneGateway",
                    )
        return cls(
            host=host,
            port=port,
            tls_cert=cert,
            tls_key=key,
            path_ws=phone.get("path_ws", "/ws"),
            max_sessions=int(phone.get("max_sessions", 1)),
        )

    @property
    def session(self) -> PhoneSession | None:
        return self._session

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        cert, key = ensure_self_signed_cert(self.tls_cert, self.tls_key)
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(cert, key)

        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(
            self.runner, self.host, self.port, ssl_context=ssl_ctx
        )
        await self.site.start()
        logger.info(
            f"PhoneGateway HTTPS+WSS at https://{self.host}:{self.port} "
            f"(ws path {self.path_ws})",
            module="PhoneGateway",
        )

    async def stop(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
        logger.info("PhoneGateway stopped", module="PhoneGateway")

    def status_dict(self) -> dict[str, Any]:
        if not self._session:
            return {"connected": False}
        return {"connected": True, **self._session.status_dict()}

    def _html_response(self, path: Path) -> web.StreamResponse:
        if not path.is_file():
            return web.Response(text="phone UI missing", status=404)
        # 避免手机浏览器强缓存旧版 HTML
        return web.FileResponse(
            path,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        return self._html_response(_ASSETS_DIR / "index.html")

    async def _handle_legacy(self, request: web.Request) -> web.StreamResponse:
        """经典简洁前端（index.legacy.html），由 nekomomo 界面内切换入口打开。"""
        return self._html_response(_ASSETS_DIR / "index.legacy.html")

    async def _handle_ca_cert(self, request: web.Request) -> web.StreamResponse:
        """下载 CA 证书：Android/iOS 安装为信任锚，去除地址栏红叉。"""
        path = Path(self.tls_cert)
        if not path.is_file():
            return web.Response(text="cert missing", status=404)
        # 用 application/octet-stream 强制下载：部分手机浏览器对
        # application/x-x509-ca-cert 会尝试内联打开/安装而不弹下载。
        return web.Response(
            body=path.read_bytes(),
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="open-xiaoai-phone-ca.crt"',
                "Cache-Control": "no-store",
            },
        )

    async def _handle_manifest(self, request: web.Request) -> web.StreamResponse:
        path = _ASSETS_DIR / "manifest.webmanifest"
        if not path.is_file():
            return web.Response(text="manifest missing", status=404)
        return web.FileResponse(
            path,
            headers={
                "Content-Type": "application/manifest+json; charset=utf-8",
                "Cache-Control": "no-cache",
            },
        )

    async def _handle_sw(self, request: web.Request) -> web.StreamResponse:
        path = _ASSETS_DIR / "sw.js"
        if not path.is_file():
            return web.Response(text="sw missing", status=404)
        # Service-Worker-Allowed 确保 scope 可为 /
        return web.FileResponse(
            path,
            headers={
                "Content-Type": "application/javascript; charset=utf-8",
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache",
            },
        )

    async def _handle_speakers(self, request: web.Request) -> web.Response:
        """同域拉取在线音箱列表（不依赖 WebSocket / 麦克风）。"""
        try:
            from core.devices import list_speakers

            data = await list_speakers()
            return web.json_response(
                {"success": True, "data": data},
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            logger.warning(f"list speakers failed: {exc}", module="PhoneGateway")
            return web.json_response(
                {"success": False, "error": str(exc)},
                status=500,
            )

    async def _on_session_force_idle(
        self, session: PhoneSession, reason: str
    ) -> None:
        from core.wakeup_session import EventManager

        if getattr(EventManager, "clear_phone_owner", None):
            EventManager.clear_phone_owner(reason=reason)

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        if self._session is not None and not self._session.ws.closed:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json(
                {"type": MSG_ERROR, "code": ERROR_BUSY, "message": "phone session busy"}
            )
            await ws.close()
            return ws

        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        loop = self._loop or asyncio.get_running_loop()
        session = PhoneSession(
            ws, loop, on_force_idle=self._on_session_force_idle
        )
        self._session = session
        try:
            await session.start()
            logger.info("Phone WebSocket connected", module="PhoneGateway")

            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await session.handle_binary(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await session.handle_text(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.ERROR):
                    break
        except Exception as exc:
            logger.warning(f"Phone WS error: {exc}", module="PhoneGateway")
        finally:
            try:
                await session.close()
            except Exception as exc:
                logger.warning(f"Phone WS close error: {exc}", module="PhoneGateway")
            finally:
                if self._session is session:
                    self._session = None
                logger.info("Phone WebSocket disconnected", module="PhoneGateway")

        return ws
