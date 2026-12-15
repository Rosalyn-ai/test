"""US-09.4 报告只读分享链接。

覆盖无状态 HMAC 分享令牌的生成/校验，以及分享接口的鉴权边界：
- 生成链接需要登录，且只能分享自己有权查看的报告
- 链接本身免登录只读访问，返回 HTML
- 篡改签名、格式非法、已过期的令牌一律 403，不泄露内部信息

令牌校验不依赖真实等待，过期通过构造 payload 模拟。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.modules import sharing
from tests.helpers import login


# ---- 令牌生成与校验（纯函数） ----

def test_create_and_verify_roundtrip() -> None:
    run_id = "11111111-1111-1111-1111-111111111111"
    token, _ = sharing.create_share_token(run_id, ttl_seconds=120)
    assert sharing.verify_share_token(token) == run_id


def test_verify_rejects_tampered_payload() -> None:
    run_id = "22222222-2222-2222-2222-222222222222"
    token, _ = sharing.create_share_token(run_id, ttl_seconds=120)
    payload_b64, sig = token.split(".", 1)
    raw = json.loads(sharing._b64decode(payload_b64))
    raw["run"] = "33333333-3333-3333-3333-333333333333"
    tampered_payload = sharing._b64encode(
        json.dumps(raw, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    with pytest.raises(ValueError):
        sharing.verify_share_token(f"{tampered_payload}.{sig}")


def test_verify_rejects_bad_signature() -> None:
    run_id = "44444444-4444-4444-4444-444444444444"
    token, _ = sharing.create_share_token(run_id, ttl_seconds=120)
    payload_b64, _ = token.split(".", 1)
    bad_sig = sharing._b64encode(hmac.new(b"wrong-key", b"x", hashlib.sha256).digest())
    with pytest.raises(ValueError):
        sharing.verify_share_token(f"{payload_b64}.{bad_sig}")


def test_verify_rejects_malformed_and_expired() -> None:
    assert_share_invalid("not-a-token")
    assert_share_invalid("plainstring.with.extra.dots")

    # 构造一个已过期的合法签名令牌
    run_id = "55555555-5555-5555-5555-555555555555"
    payload = {"run": run_id, "exp": int(time.time()) - 10, "nonce": "x"}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = sharing._b64encode(hmac.new(sharing._secret().encode(), raw, hashlib.sha256).digest())
    with pytest.raises(ValueError) as exc:
        sharing.verify_share_token(f"{sharing._b64encode(raw)}.{sig}")
    assert "过期" in str(exc.value)


def assert_share_invalid(token: str) -> None:
    with pytest.raises(ValueError):
        sharing.verify_share_token(token)


# ---- 分享接口鉴权边界 ----

def test_share_endpoint_requires_login(client: TestClient) -> None:
    run_id = uuid.uuid4()
    response = client.post(
        f"/api/v1/runs/{run_id}/report/share", json={"ttlSeconds": 120}
    )
    assert response.status_code == 401


def test_ttl_seconds_bounds_are_enforced(client: TestClient) -> None:
    login(client)
    run_id = uuid.uuid4()
    for bad_ttl in (0, 59, 30 * 24 * 3600 + 1):
        response = client.post(
            f"/api/v1/runs/{run_id}/report/share", json={"ttlSeconds": bad_ttl}
        )
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_ERROR"


def test_shared_report_rejects_invalid_token_without_leaking(client: TestClient) -> None:
    # 免登录访问，但令牌非法应 403，且不回显令牌内容
    response = client.get("/api/v1/shared/report/totally.invalid", headers={"X-Request-Id": "share-1"})
    assert response.status_code == 403
    assert response.json()["code"] == "SHARE_LINK_INVALID"
    assert "totally.invalid" not in response.text
    assert response.json()["requestId"] == "share-1"


def test_share_token_payload_is_url_safe() -> None:
    run_id = "66666666-6666-6666-6666-666666666666"
    token, expires_at = sharing.create_share_token(run_id, ttl_seconds=300)
    # base64url 不含 + / =，令牌可直接放进 URL 路径
    assert "/" not in token and "+" not in token and "=" not in token
    assert expires_at > int(time.time())


# ---- 部署密钥与兜底常量（Issue #45） ----

def _sign(raw: bytes, key: str) -> str:
    return sharing._b64encode(hmac.new(key.encode("utf-8"), raw, hashlib.sha256).digest())


def test_production_without_master_key_refuses_to_sign(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHITEST_ENV", "production")
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(AppError) as error:
            sharing.require_share_secret()
        assert error.value.code == "SHARE_SECRET_MISSING"
        # 校验侧统一转成 ValueError，由接口层返回 403，不泄露部署配置状态
        with pytest.raises(ValueError):
            sharing.verify_share_token("anything.here")
    finally:
        get_settings.cache_clear()


def test_fallback_signed_token_rejected_in_production(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZHITEST_ENV", "production")
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "")
    get_settings.cache_clear()
    try:
        payload = {"run": str(uuid.uuid4()), "exp": int(time.time()) + 600, "nonce": "x"}
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        token = f"{sharing._b64encode(raw)}.{_sign(raw, sharing._DEV_FALLBACK_SECRET)}"
        response = client.get(f"/api/v1/shared/report/{token}")
        assert response.status_code == 403
        assert response.json()["code"] == "SHARE_LINK_INVALID"
        assert token not in response.text
    finally:
        get_settings.cache_clear()


def test_configured_master_key_replaces_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "a-real-32-character-deployment-key-0001"
    monkeypatch.setenv("ZHITEST_SECRET_KEY", key)
    get_settings.cache_clear()
    try:
        assert sharing.require_share_secret() == key
        assert sharing._secret() != sharing._DEV_FALLBACK_SECRET
    finally:
        get_settings.cache_clear()


def test_rotating_master_key_invalidates_previous_token(monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = "77777777-7777-7777-7777-777777777777"
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "first-32-character-deployment-key-01")
    get_settings.cache_clear()
    try:
        token, _ = sharing.create_share_token(run_id, ttl_seconds=600)
        assert sharing.verify_share_token(token) == run_id
        monkeypatch.setenv("ZHITEST_SECRET_KEY", "second-32-character-deployment-key-1")
        get_settings.cache_clear()
        with pytest.raises(ValueError):
            sharing.verify_share_token(token)
        # 用先前那把密钥签名的兜底常量也不能通过
        payload = {"run": run_id, "exp": int(time.time()) + 600, "nonce": "x"}
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        forged = f"{sharing._b64encode(raw)}.{_sign(raw, sharing._DEV_FALLBACK_SECRET)}"
        with pytest.raises(ValueError):
            sharing.verify_share_token(forged)
    finally:
        get_settings.cache_clear()
