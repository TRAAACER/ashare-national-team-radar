"""本机边界、错误响应与通知凭据投影。"""

from __future__ import annotations

import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


MASK = "********"
CREDENTIALS = frozenset({
    "feishu_webhook", "feishu_secret", "wecom_webhook", "personal_wechat_key", "custom_webhook_url",
})
# app.py 只监听回环地址；testserver 是 Starlette TestClient 的默认本地主机。
_LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\]|testserver)(?::[0-9]{1,5})?", re.ASCII)


def public_settings(values: dict[str, Any]) -> dict[str, Any]:
    return {key: MASK if key in CREDENTIALS and value else value for key, value in values.items()}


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
        if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            origin = headers.get("origin")
            if origin is not None and origin.lower() != f"{scope['scheme']}://{host}":
                trusted = False
            if headers.get("sec-fetch-site") in ("same-site", "cross-site"):
                trusted = False

        async def guarded_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["X-Content-Type-Options"] = "nosniff"
                response_headers["X-Frame-Options"] = "DENY"
                if scope["path"].startswith("/api/"):
                    response_headers["Cache-Control"] = "no-store"
            await send(message)

        if not trusted:
            await JSONResponse({"detail": "仅允许本机同源操作"}, status_code=403)(scope, receive, guarded_send)
            return
        await self.app(scope, receive, guarded_send)


def install_http_guards(app: FastAPI) -> None:
    app.add_middleware(LocalBoundary)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic 的 input / ctx 可能含完整设置表单、原始密钥或不可 JSON 序列化的浮点数。
        details = [{k: e.get(k) for k in ("loc", "msg", "type")} for e in exc.errors()]
        return JSONResponse({"detail": details}, status_code=422)
