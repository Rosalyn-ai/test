"""US-09.4 报告只读分享链接。

设计一个**无状态、HMAC 签名**的分享令牌：

    token = base64url(payload_json) "." base64url(hmac_sha256(payload_json))

payload 里放 run_id、过期时间戳和随机 nonce。服务端不保存令牌，
因此不引入数据库迁移；校验时只验证签名与过期时间，任何篡改都会失败。
签名密钥复用 ``ZHITEST_SECRET_KEY``（与 hash_token、配置密钥加密同一把）。
仅 test / development 允许回退到固定常量；生产环境缺少合格的部署密钥时
拒绝签发与校验，避免源码里的常量被拿来伪造任意 run_id 的分享链接。
轮换部署密钥后，所有已签发的链接立即失效。

只读分享只能查看数据报告，不暴露会话、不写库、不受角色影响。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError

# 仅 test / development 使用的兜底密钥。生产环境必须通过 ZHITEST_SECRET_KEY 配置，
# 否则源码里的常量会让任何人都能为任意 run_id 伪造有效的只读分享链接。
_DEV_FALLBACK_SECRET = "zhitest-dev-share-secret-change-me"
# 与 system_settings.service._secret_cipher() 的部署密钥门槛保持一致。
_MIN_SECRET_LENGTH = 32


def require_share_secret() -> str:
    """返回分享令牌的签名密钥；生产环境缺密钥时直接拒绝签发。

    与 core.security.hash_token()、system_settings.service._secret_cipher()
    共用同一把 ZHITEST_SECRET_KEY，轮换密钥后已签发的链接立即失效。
    """
    settings = get_settings()
    master = settings.secret_key.strip()
    if len(master) >= _MIN_SECRET_LENGTH:
        return master
    if settings.env in {"test", "development"}:
        return _DEV_FALLBACK_SECRET
    raise AppError(
        503,
        "SHARE_SECRET_MISSING",
        "生产环境需配置至少 32 位 ZHITEST_SECRET_KEY 才能使用报告分享",
    )


def _secret() -> str:
    try:
        return require_share_secret()
    except AppError as exc:
        # 校验侧统一走 ValueError，由 read_shared_report 转成 403 SHARE_LINK_INVALID，
        # 避免把部署配置错误暴露成 500 或泄露密钥状态。
        raise ValueError("分享链接不可用") from exc


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def create_share_token(run_id: str, ttl_seconds: int = 7 * 24 * 3600) -> tuple[str, int]:
    """为某个 run 生成分享令牌，返回 (token, 过期时间戳)。"""
    expires_at = int(time.time()) + int(ttl_seconds)
    payload: dict[str, Any] = {
        "run": run_id,
        "exp": expires_at,
        "nonce": _b64encode(hashlib.sha256(f"{run_id}:{expires_at}:{time.time_ns()}".encode()).digest()[:9]),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = hmac.new(_secret().encode("utf-8"), raw, hashlib.sha256).digest()
    return f"{_b64encode(raw)}.{_b64encode(signature)}", expires_at


def verify_share_token(token: str) -> str:
    """校验令牌并返回 run_id；签名无效或已过期抛 ValueError。"""
    try:
        encoded_payload, encoded_sig = token.split(".", 1)
        raw = _b64decode(encoded_payload)
        expected = hmac.new(_secret().encode("utf-8"), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64decode(encoded_sig)):
            raise ValueError("签名无效")
        payload = json.loads(raw.decode("utf-8"))
        run_id = payload["run"]
        expires_at = int(payload["exp"])
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run 无效")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("分享链接无效") from exc
    if expires_at <= int(time.time()):
        raise ValueError("分享链接已过期")
    return run_id
