"""本机边界、错误响应与通知凭据投影。"""

from __future__ import annotations

import logging
import re
import sqlite3
import traceback
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config import DEFAULT_SETTINGS


logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 1024 * 1024
PUBLIC_FIELDS = frozenset(DEFAULT_SETTINGS) | {"autostart_info", "current_scale", "provenance_cutover_date"}
MASK = "********"
CREDENTIALS = frozenset({
    "feishu_webhook", "feishu_secret", "wecom_webhook", "personal_wechat_key", "custom_webhook_url",
})
# app.py 只监听回环地址；testserver 是 Starlette TestClient 的默认本地主机。
_LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\]|testserver)(?::[0-9]{1,5})?", re.ASCII)


def public_settings(values: dict[str, Any]) -> dict[str, Any]:
    return {
        key: MASK if key in CREDENTIALS and value else value
        for key, value in values.items() if key in PUBLIC_FIELDS
    }


def settings_patch(values: dict[str, Any]) -> dict[str, Any]:
    # 回传占位符保留服务端密钥，显式空串仍表示清除。
    return {key: value for key, value in values.items() if key not in CREDENTIALS or value != MASK}


class LocalBoundary:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        trusted = len(headers.getlist("host")) == 1 and _LOCAL_HOST.fullmatch(host)
        if host.partition(":")[0] == "testserver" and (scope.get("server") or ("",))[0] != "testserver":
            trusted = False
        mutation = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        if mutation:
            origins = headers.getlist("origin")
            sites = headers.getlist("sec-fetch-site")
            if origins and (len(origins) != 1 or origins[0].lower() != f"{scope['scheme']}://{host}"):
                trusted = False
            if sites and (len(sites) != 1 or sites[0].lower() not in ("none", "same-origin")):
                trusted = False
        started = False

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                response_headers = MutableHeaders(scope=message)
                response_headers["X-Content-Type-Options"] = "nosniff"
                response_headers["X-Frame-Options"] = "DENY"
                response_headers["Referrer-Policy"] = "no-referrer"
                response_headers["Cross-Origin-Resource-Policy"] = "same-origin"
                if scope["path"] == "/" or scope["path"].startswith("/static/"):
                    response_headers["Content-Security-Policy"] = (
                        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                        "img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
                        "frame-ancestors 'none'; form-action 'self'"
                    )
                    response_headers["Cache-Control"] = "no-cache"
                if scope["path"].startswith("/api/"):
                    response_headers["Cache-Control"] = "no-store"
            await send(message)

        async def reject(code: int, detail: str, headers: dict[str, str] | None = None) -> None:
            await JSONResponse({"detail": detail}, status_code=code, headers=headers)(scope, receive, guarded_send)

        if not trusted:
            await reject(403, "仅允许本机同源操作")
            return

        reader = receive
        if mutation and scope["path"].startswith("/api/"):
            # 限制实际读取字节数；分块传输没有 Content-Length。合法最长笔记即使
            # 全由 JSON 的 UTF-16 转义对组成，连同标签仍可在 1 MiB 内提交。
            lengths = headers.getlist("content-length")
            if lengths:
                if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
                    await reject(400, "请求长度无效")
                    return
                if int(lengths[0]) > MAX_BODY_BYTES:
                    await reject(413, "请求内容过大")
                    return
            types = headers.getlist("content-type")
            media = types[0].partition(";")[0].strip().lower() if types else ""
            if len(types) > 1 or (media and media != "application/json" and not media.endswith("+json")):
                await reject(415, "请提交 JSON 请求")
                return
            raw: bytearray | None = bytearray()
            while True:
                part = await receive()
                if part["type"] == "http.disconnect":
                    return
                chunk = part.get("body", b"")
                if len(raw) + len(chunk) > MAX_BODY_BYTES:
                    await reject(413, "请求内容过大")
                    return
                raw.extend(chunk)
                if not part.get("more_body"):
                    break

            async def replay() -> Message:
                nonlocal raw
                if raw is None:
                    return await receive()
                data = bytes(raw)
                raw = None
                return {"type": "http.request", "body": data, "more_body": False}

            reader = replay

        try:
            await self.app(scope, reader, guarded_send)
        except Exception as exc:
            if started:
                raise
            # 请求体、URL 查询与异常文本可能带推送密钥，仅记录类型与代码位置。
            frames = traceback.extract_tb(exc.__traceback__)
            locations = " -> ".join(f"{f.name}:{f.lineno}" for f in frames)
            logger.error("本机 API 异常 %s (%s)", type(exc).__name__, locations)
            if isinstance(exc, sqlite3.OperationalError) and (
                (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                or "database is locked" in str(exc).lower()
            ):
                await reject(503, "数据库正忙，请稍后重试", {"Retry-After": "1"})
            else:
                await reject(500, "服务处理失败，请检查运行日志")


def install_http_guards(app: FastAPI) -> None:
    app.add_middleware(LocalBoundary)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic 的 input / ctx 可能含完整设置表单、原始密钥或不可 JSON 序列化的浮点数。
        details = [{k: e.get(k) for k in ("loc", "msg", "type")} for e in exc.errors()]
        return JSONResponse({"detail": details}, status_code=422)
