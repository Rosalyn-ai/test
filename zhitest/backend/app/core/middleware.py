from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.request_context import request_id_var

logger = logging.getLogger("zhitest.access")
_RID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _cookie(name: str, value: str, max_age: int, secure: bool) -> bytes:
    parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts).encode("ascii")


class AuthGateMiddleware:
    """未登录访问受保护接口时直接 401，避免畸形 JSON 先返回 422。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        # /api/v1/pytest/validate 是纯静态校验（ast.parse，不执行草稿代码），
        # 设计上免登录供生成侧在提交审核前调用；其余 /api/v1 接口仍需会话。
        public = (
            path in {
                "/api/v1/health",
                "/api/v1/auth/login",
                "/api/v1/pytest/validate",
            }
            or path.startswith("/api/v1/shared/report/")  # US-09.4 只读分享链接免登录
            or not path.startswith("/api/")
        )
        if method == "OPTIONS" or public:
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        if f"{settings.session_cookie_name}=" not in headers.get("cookie", ""):
            from app.core.responses import error_body

            payload = json.dumps(error_body("UNAUTHORIZED", "未登录或登录已失效"), ensure_ascii=False).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": payload})
            return
        await self.app(scope, receive, send)


class RequestContextMiddleware:
    """生成 requestId，并在成功响应上刷新 HttpOnly 会话 Cookie。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        incoming = headers.get("x-request-id", "")
        rid = incoming if _RID_RE.fullmatch(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["request_id"] = rid
        status_code = 500
        started = time.perf_counter()
        settings = get_settings()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                raw = list(message.get("headers") or [])
                raw.append((b"x-request-id", rid.encode("ascii")))
                state: dict[str, Any] = scope.get("state") or {}
                if state.get("clear_session_cookie"):
                    raw.append(
                        (
                            b"set-cookie",
                            _cookie(settings.session_cookie_name, "", 0, settings.cookie_secure),
                        )
                    )
                elif status_code < 400 and state.get("refreshed_session_token"):
                    raw.append(
                        (
                            b"set-cookie",
                            _cookie(
                                settings.session_cookie_name,
                                str(state["refreshed_session_token"]),
                                settings.session_ttl_seconds,
                                settings.cookie_secure,
                            ),
                        )
                    )
                message["headers"] = raw
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "%s %s -> %s %.1fms",
                scope.get("method", "-"),
                scope.get("path", "-"),
                status_code,
                elapsed_ms,
            )
            request_id_var.reset(token)
