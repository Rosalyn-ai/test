"""系统配置板块：读写、权限、校验、审计与运行时生效。

追踪的验收点：
- TC-CONFIG-009 未登录 401、非管理员 403
- 默认值 / 来源标记、更新与恢复默认、密钥脱敏、审计落库
- Issue #27 输入校验、#28 审计准确性、#30 defaultValue 不被覆盖污染

注意两个全局状态，本文件的 autouse fixture 会在每个用例前后清理：
- system_settings 表不在 conftest._truncate() 的表清单里；
- app.core.config._RUNTIME_OVERRIDES 是进程级全局，且 get_settings() 带 lru_cache。
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, _RUNTIME_OVERRIDES, get_settings, runtime_override_fields
from app.core.security import hash_password
from app.db.session import engine
from app.models.audit import AuditLog
from app.models.system_setting import SystemSetting
from app.models.user import User
from app.modules.system_settings.service import KEEP_SECRET, load_on_startup, report_model_settings, settings_load_status
from tests.helpers import login

SETTINGS_URL = "/api/v1/settings"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """清理配置表与进程级运行时覆盖，避免污染其他测试文件。"""
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "test-only-master-for-settings-123456789")
    saved = dict(_RUNTIME_OVERRIDES)

    def reset() -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM system_settings"))
        _RUNTIME_OVERRIDES.clear()
        get_settings.cache_clear()

    reset()
    yield
    reset()
    _RUNTIME_OVERRIDES.update(saved)
    get_settings.cache_clear()


def _items(response) -> dict[str, dict]:
    assert response.status_code == 200, response.text
    return {item["key"]: item for item in response.json()["data"]["items"]}


def _audits(db_session: Session, action: str) -> list[AuditLog]:
    db_session.expire_all()
    return list(db_session.scalars(select(AuditLog).where(AuditLog.action == action)).all())


def _put(client: TestClient, changes: dict):
    return client.put(SETTINGS_URL, json={"changes": changes})


def _make_member(db_session: Session) -> None:
    now = datetime.now(timezone.utc)
    db_session.add(
        User(
            username="alice",
            password_hash=hash_password("Alice_Pass_123"),
            display_name="Alice",
            role="member",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()


# ---- 权限 ----

def test_settings_requires_login(client: TestClient) -> None:
    assert client.get(SETTINGS_URL).status_code == 401


def test_settings_forbids_member(client: TestClient, db_session: Session) -> None:
    _make_member(db_session)
    assert login(client, "alice", "Alice_Pass_123").status_code == 200
    assert client.get(SETTINGS_URL).status_code == 403
    assert _put(client, {"llm.model": "nope"}).status_code == 403
    assert client.post(f"{SETTINGS_URL}/reset").status_code == 403
    assert client.get(f"{SETTINGS_URL}/audit").status_code == 403


# ---- 读取默认值 ----

def test_read_returns_environment_defaults(client: TestClient) -> None:
    login(client)
    from app.modules.system_settings.registry import SPECS

    items = _items(client.get(SETTINGS_URL))
    # US-10.2 新增限额配置后，清单长度以注册表为准，保持「全部来自环境变量」的验收口径。
    assert len(items) == len(SPECS)
    assert all(item["source"] == "environment" for item in items.values())
    assert all(item["customized"] is False for item in items.values())
    assert items["llm.model"]["defaultValue"] == Settings().llm_model
    assert items["llm.model"]["value"] == Settings().llm_model
    overview = client.get(SETTINGS_URL).json()["data"]["overview"]
    assert overview["role"] == "admin"


# ---- 更新与运行时生效 ----

def test_update_writes_database_and_refreshes_runtime(client: TestClient) -> None:
    login(client)
    items = _items(_put(client, {"llm.model": "custom-model-v2"}))
    assert items["llm.model"]["value"] == "custom-model-v2"
    assert items["llm.model"]["source"] == "database"
    assert items["llm.model"]["customized"] is True
    assert get_settings().llm_model == "custom-model-v2"
    assert "llm_model" in runtime_override_fields()


def test_default_value_is_not_polluted_by_override(client: TestClient) -> None:
    """Issue #30：存在覆盖时 defaultValue 仍是环境变量默认值，reset 前后一致。"""
    login(client)
    baseline = Settings().llm_model
    _put(client, {"llm.model": "custom-model-v2"})

    after = _items(client.get(SETTINGS_URL))["llm.model"]
    assert after["value"] == "custom-model-v2"
    assert after["defaultValue"] == baseline
    assert after["defaultValue"] != after["value"]

    restored = _items(client.post(f"{SETTINGS_URL}/reset"))["llm.model"]
    assert restored["defaultValue"] == baseline
    assert restored["value"] == baseline
    assert restored["source"] == "environment"


def test_reset_clears_runtime_overrides(client: TestClient) -> None:
    login(client)
    _put(client, {"llm.model": "custom-model-v2"})
    assert runtime_override_fields() == ["llm_model"]
    client.post(f"{SETTINGS_URL}/reset")
    assert runtime_override_fields() == []
    assert get_settings().llm_model == Settings().llm_model


# ---- 输入校验（Issue #27） ----

@pytest.mark.parametrize("bad", ["NOT_A_LEVEL", "TRACE", "", "  "])
def test_log_level_rejects_invalid_values(client: TestClient, bad: str) -> None:
    login(client)
    response = _put(client, {"limits.logLevel": bad})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("good", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_log_level_accepts_standard_values(client: TestClient, good: str) -> None:
    login(client)
    assert _items(_put(client, {"limits.logLevel": good}))["limits.logLevel"]["value"] == good


def test_log_level_normalizes_case_and_whitespace(client: TestClient) -> None:
    login(client)
    assert _items(_put(client, {"limits.logLevel": "  info "}))["limits.logLevel"]["value"] == "INFO"


@pytest.mark.parametrize("bad", ["not-a-url", "ftp://api.example.com", "https://", "javascript:alert(1)"])
def test_llm_base_url_rejects_invalid_values(client: TestClient, bad: str) -> None:
    login(client)
    response = _put(client, {"llm.baseUrl": bad})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_llm_base_url_accepts_http_url(client: TestClient) -> None:
    login(client)
    url = "https://api.example.com/v1"
    assert _items(_put(client, {"llm.baseUrl": url}))["llm.baseUrl"]["value"] == url


def test_llm_model_rejects_empty_string(client: TestClient) -> None:
    login(client)
    response = _put(client, {"llm.model": "   "})
    assert response.status_code == 422, response.text


def test_existing_validation_still_works(client: TestClient) -> None:
    """回归：原有边界校验不能被新增规则破坏。"""
    login(client)
    for changes in (
        {"limits.sessionTtlSeconds": 30},
        {"limits.sessionTtlSeconds": "7200"},
        {"security.targetAllowlist": ""},
        {"unknown.key": "x"},
    ):
        response = _put(client, changes)
        assert response.status_code == 422, (changes, response.text)


def test_failed_validation_does_not_write_audit(client: TestClient, db_session: Session) -> None:
    login(client)
    _put(client, {"limits.logLevel": "NOT_A_LEVEL"})
    assert _audits(db_session, "settings.update") == []


# ---- 密钥处理 ----

def test_secret_is_masked_and_placeholder_keeps_value(client: TestClient) -> None:
    login(client)
    secret = "sk-unit-test-SECRET-1234567890"
    masked = _items(_put(client, {"llm.apiKey": secret}))["llm.apiKey"]["value"]
    assert secret not in masked
    assert masked.startswith("sk-u") and masked.endswith("7890")

    kept = _items(_put(client, {"llm.apiKey": KEEP_SECRET}))["llm.apiKey"]
    assert kept["value"] == masked
    assert kept["source"] == "database"

    cleared = _items(_put(client, {"llm.apiKey": ""}))["llm.apiKey"]
    assert cleared["source"] == "environment"
    assert cleared["customized"] is False


def test_secret_never_appears_in_audit(client: TestClient, db_session: Session) -> None:
    login(client)
    secret = "sk-unit-test-SECRET-1234567890"
    _put(client, {"llm.apiKey": secret})
    for audit in _audits(db_session, "settings.update"):
        assert secret not in str(audit.detail)


# ---- 审计准确性（Issue #28） ----

def test_keep_secret_only_writes_no_audit(client: TestClient, db_session: Session) -> None:
    """只回传占位符时实际 0 项变更，不应产生 settings.update。"""
    login(client)
    assert _put(client, {"llm.apiKey": KEEP_SECRET}).status_code == 200
    assert _audits(db_session, "settings.update") == []


def test_audit_records_only_actual_changes(client: TestClient, db_session: Session) -> None:
    login(client)
    _put(client, {"llm.model": "custom-v3", "llm.apiKey": KEEP_SECRET})
    audits = _audits(db_session, "settings.update")
    assert len(audits) == 1
    assert audits[0].detail == {"keys": ["llm.model"]}
    assert audits[0].resource_id == "llm.model"


def test_audit_resource_id_stays_within_column_limit(client: TestClient, db_session: Session) -> None:
    """AuditLog.resource_id 是 String(64)，多个 key 拼接会超长。"""
    login(client)
    changes = {
        "llm.model": "custom-v3",
        "llm.baseUrl": "https://api.example.com",
        "limits.logLevel": "DEBUG",
        "limits.sessionTtlSeconds": 3600,
        "security.targetAllowlist": "example.com",
        "security.corsOrigins": "http://localhost:5173",
    }
    assert _put(client, changes).status_code == 200
    audit = _audits(db_session, "settings.update")[0]
    assert audit.resource_id == "multiple"
    assert len(audit.resource_id) <= 64
    assert len(audit.detail["keys"]) == 6


def test_reset_writes_audit_and_restores_all_defaults(client: TestClient, db_session: Session) -> None:
    login(client)
    _put(client, {"llm.model": "custom-v3", "limits.sessionTtlSeconds": 3600})
    items = _items(client.post(f"{SETTINGS_URL}/reset"))
    assert all(item["source"] == "environment" for item in items.values())
    assert get_settings().llm_model == Settings().llm_model
    assert get_settings().session_ttl_seconds == Settings().session_ttl_seconds
    resets = _audits(db_session, "settings.reset")
    assert len(resets) == 1
    assert resets[0].resource_id == "all"


def test_audit_endpoint_lists_changes(client: TestClient) -> None:
    login(client)
    _put(client, {"llm.model": "custom-v3"})
    client.post(f"{SETTINGS_URL}/reset")
    actions = [item["action"] for item in client.get(f"{SETTINGS_URL}/audit").json()["data"]["items"]]
    assert "settings.update" in actions
    assert "settings.reset" in actions


def test_secret_encrypted_and_worker_can_read(client: TestClient, db_session: Session) -> None:
    login(client)
    marker = "model-secret-in-tests-only"
    assert _put(client, {"llm.apiKey": marker}).status_code == 200
    row = db_session.scalar(select(SystemSetting).where(SystemSetting.key == "llm.apiKey"))
    assert row and isinstance(row.value, dict) and marker not in str(row.value)
    assert report_model_settings(db_session).llm_api_key == marker
    assert get_settings().llm_api_key == marker
    assert _put(client, {"llm.apiKey": marker}).status_code == 200
    assert len(_audits(db_session, "settings.update")) == 1


def test_startup_migrates_old_secret_once(db_session: Session) -> None:
    db_session.add(SystemSetting(key="llm.apiKey", value="legacy-test-value"))
    db_session.commit()
    load_on_startup()
    db_session.expire_all()
    row = db_session.scalar(select(SystemSetting).where(SystemSetting.key == "llm.apiKey"))
    assert row and isinstance(row.value, dict)
    encrypted = row.value
    assert report_model_settings(db_session).llm_api_key == "legacy-test-value"
    load_on_startup()
    db_session.refresh(row)
    assert encrypted == row.value


def test_missing_master_does_not_persist_secret(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "")
    get_settings.cache_clear()
    login(client)
    assert _put(client, {"llm.apiKey": "no-plaintext", "llm.model": "changed"}).status_code == 422
    assert db_session.scalar(select(SystemSetting)) is None
    assert not _audits(db_session, "settings.update")


def test_noop_updates_do_not_create_overrides_or_audits(client: TestClient, db_session: Session) -> None:
    login(client)
    changes = {"limits.logLevel": Settings().log_level, "limits.sessionTtlSeconds": 3600}
    for _ in range(2):
        items = _items(_put(client, changes))
        assert items["limits.logLevel"]["source"] == "environment"
    _put(client, {"llm.apiKey": ""})
    audits = _audits(db_session, "settings.update")
    assert len(audits) == 1
    assert audits[0].detail == {"keys": ["limits.sessionTtlSeconds"]}


def test_wrong_deployment_key_never_returns_ciphertext_as_model_key(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.errors import AppError

    login(client)
    assert _put(client, {"llm.apiKey": "dummy-key-only"}).status_code == 200
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "a-different-deployment-key-for-testing")
    with pytest.raises(AppError) as error:
        report_model_settings(db_session)
    assert error.value.code == "SETTINGS_KEY_ERROR"


# ---- 启动装载状态可见性（Issue #46） ----

def test_startup_status_ok_after_clean_load() -> None:
    status = load_on_startup()
    assert status.ok and status.reason is None
    assert settings_load_status() == status
    assert status.as_dict() == {"status": "ok", "code": None, "overrides": 0}


def test_startup_decrypt_failure_is_visible_and_atomic(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.system_settings.service import _seal

    db_session.add(SystemSetting(key="llm.apiKey", value=_seal("dummy-key")))
    db_session.commit()
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "a-different-32-char-deployment-key")
    get_settings.cache_clear()
    try:
        status = load_on_startup()
        assert not status.ok
        assert status.reason == "SETTINGS_KEY_ERROR"
        # apply_overrides 失败时不得写入半套运行时覆盖
        assert _RUNTIME_OVERRIDES == {}
        assert settings_load_status() is not None
        assert settings_load_status().as_dict()["status"] == "degraded"
    finally:
        get_settings.cache_clear()


def test_startup_pending_migration_is_reported(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(SystemSetting(key="llm.apiKey", value="legacy-plaintext"))
    db_session.commit()
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "")
    get_settings.cache_clear()
    try:
        status = load_on_startup()
        assert not status.ok
        assert status.reason == "SETTINGS_MIGRATION_PENDING"
        assert status.overrides >= 1
        db_session.expire_all()
        row = db_session.scalar(select(SystemSetting).where(SystemSetting.key == "llm.apiKey"))
        assert row and isinstance(row.value, str)  # 缺密钥时不得改成加密值
    finally:
        get_settings.cache_clear()


def test_startup_migration_error_is_classified(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(SystemSetting(key="llm.apiKey", value="legacy-plaintext"))
    db_session.commit()

    def boom(_value: str):
        raise RuntimeError("migration failed")

    monkeypatch.setattr("app.modules.system_settings.service._seal", boom)
    status = load_on_startup()
    assert not status.ok
    assert status.reason == "SETTINGS_LOAD_FAILED"


def test_health_exposes_degraded_status(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.system_settings.service import _seal

    db_session.add(SystemSetting(key="llm.apiKey", value=_seal("dummy-key")))
    db_session.commit()
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "another-different-32-char-key-0001")
    get_settings.cache_clear()
    try:
        load_on_startup()
        health = client.get("/api/v1/health")
        assert health.status_code == 200  # 保持 200，避免探针触发重启风暴
        assert health.json()["data"]["settings"]["status"] == "degraded"
        assert health.json()["data"]["settings"]["code"] == "SETTINGS_KEY_ERROR"
        login(client)
        # 解密失败时配置接口仍按既有语义返回 503，不把密文当配置值返回
        settings_response = client.get(SETTINGS_URL)
        assert settings_response.status_code == 503
        assert settings_response.json()["code"] == "SETTINGS_KEY_ERROR"
    finally:
        get_settings.cache_clear()


def test_overview_exposes_pending_migration_status(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(SystemSetting(key="llm.apiKey", value="legacy-plaintext"))
    db_session.commit()
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "")
    get_settings.cache_clear()
    try:
        load_on_startup()
        login(client)
        response = client.get(SETTINGS_URL)
        assert response.status_code == 200, response.text
        status = response.json()["data"]["overview"]["settingsStatus"]
        assert status["status"] == "degraded"
        assert status["code"] == "SETTINGS_MIGRATION_PENDING"
    finally:
        get_settings.cache_clear()
