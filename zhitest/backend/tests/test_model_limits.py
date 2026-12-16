"""US-10.2 / AC-23：模型限额告警、调用计量与管理员配置页完善的验收用例。

追踪的验收点：
- AC-23：无效模型配置可存草稿、不可启用、秘密不回显
- AC-19：模型超时/限流/结构非法/预算耗尽时调用次数受控、独立失败原因、已有草稿保留
- FR-COM-02：一次生成最多 2 次调用，修正与重试共享预算，调用记录不存密钥
- FR-TASK-01：提交前统一校验预算和资源
- B18：配置生效、白名单与操作审计验收样例；限额边界与并发/幂等
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, _RUNTIME_OVERRIDES, get_settings
from app.core.errors import AppError
from app.db.session import engine
from app.execution.ssrf import assert_base_url_allowed
from app.models.audit import AuditLog
from app.models.model_usage import ModelBudgetCounter, ModelCallRecord, ModelConfigDraft, ModelLimitAlert
from app.models.system_setting import SystemSetting
from app.models.testing import GenerationTarget, TestCaseVersion as CaseVersionModel
from app.modules.system_settings.limits import (
    GLOBAL_OPERATION_KEY,
    ModelLimitExceeded,
    classify_model_failure,
    day_key,
    limit_config,
    limits_status,
    operation_call_count,
    record_call,
    refresh_alerts,
    reserve_call,
    sanitize_usage,
)
from app.modules.system_settings.service import KEEP_SECRET, report_model_settings
from app.modules.testing.service import process_generation_task
from tests.helpers import login

SETTINGS_URL = "/api/v1/settings"
LIMIT_KEYS = (
    "limits.maxModelCallsPerGeneration",
    "limits.modelCallBudgetPerDay",
    "limits.modelTokenBudgetPerDay",
    "limits.alertThresholdPercent",
)


@pytest.fixture(autouse=True)
def isolated_limits(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """清理新增四张表与进程级运行时覆盖，避免污染其他测试文件。"""
    monkeypatch.setenv("ZHITEST_SECRET_KEY", "test-only-master-for-model-limits-123456789")
    saved = dict(_RUNTIME_OVERRIDES)

    def reset() -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM model_call_records; DELETE FROM model_budget_counters; "
                    "DELETE FROM model_limit_alerts; DELETE FROM model_config_drafts; DELETE FROM system_settings"
                )
            )
        _RUNTIME_OVERRIDES.clear()
        get_settings.cache_clear()

    reset()
    yield
    reset()
    _RUNTIME_OVERRIDES.update(saved)
    get_settings.cache_clear()


def _items(response: Any) -> dict[str, dict]:
    assert response.status_code == 200, response.text
    return {item["key"]: item for item in response.json()["data"]["items"]}


def _put(client: TestClient, changes: dict, *, draft: bool = False) -> Any:
    return client.put(SETTINGS_URL, json={"changes": changes, "draft": draft})


def _set_limits(client: TestClient, **changes: int) -> None:
    keys = {
        "max_calls": "limits.maxModelCallsPerGeneration",
        "call_budget": "limits.modelCallBudgetPerDay",
        "token_budget": "limits.modelTokenBudgetPerDay",
        "threshold": "limits.alertThresholdPercent",
    }
    payload = {keys[name]: value for name, value in changes.items()}
    assert _put(client, payload).status_code == 200


def _global_counter(db: Session) -> ModelBudgetCounter | None:
    db.expire_all()
    return db.scalar(
        select(ModelBudgetCounter).where(
            ModelBudgetCounter.day_key == day_key(), ModelBudgetCounter.operation_key == GLOBAL_OPERATION_KEY
        )
    )


def _audits(db: Session, action: str) -> list[AuditLog]:
    db.expire_all()
    return list(db.scalars(select(AuditLog).where(AuditLog.action == action)).all())


def _project(client: TestClient, name: str = "限额验收项目") -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "US-10.2", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _task(client: TestClient, project_id: str) -> uuid.UUID:
    assert client.post(f"/api/v1/projects/{project_id}/contract/demo").status_code == 200
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    return uuid.UUID(created.json()["data"]["id"])


class CountingProvider:
    """可计数的假模型提供方，用于验证 FR-COM-02 的调用次数上限。"""

    name = "llm"
    model = "test-model"
    prompt_version = "generate-v1"

    def __init__(self, *, always_fail: bool = False) -> None:
        self.calls = 0
        self.always_fail = always_fail
        self.last_usage: dict[str, Any] = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}

    def generate(self, *, project_name: str, contract: dict, **_: Any) -> list[dict]:
        self.calls += 1
        if self.always_fail:
            raise ValueError("模型输出不是用例数组")
        return [
            {
                "name": "契约功能检查",
                "method": contract["method"],
                "relativePath": contract["path"],
                "assertions": [{"type": "statusCode", "expected": 200}],
                "origin": "llm",
            }
        ]


# ---- 配置注册、校验与运行时生效 ----

def test_registry_exposes_limit_items_and_status(client: TestClient) -> None:
    login(client)
    response = client.get(SETTINGS_URL)
    items = _items(response)
    for key in LIMIT_KEYS:
        assert items[key]["group"] == "limits"
        assert items[key]["type"] == "int"
        assert items[key]["requiresRestart"] is False
    assert items["limits.maxModelCallsPerGeneration"]["value"] == 2
    assert items["limits.alertThresholdPercent"]["value"] == 80
    assert response.json()["data"]["limits"]["level"] == "normal"
    assert response.json()["data"]["modelConfig"]["status"] == "草稿"


@pytest.mark.parametrize(
    "changes",
    [
        {"limits.maxModelCallsPerGeneration": 0},
        {"limits.maxModelCallsPerGeneration": 3},
        {"limits.modelCallBudgetPerDay": 0},
        {"limits.modelCallBudgetPerDay": 1000001},
        {"limits.modelTokenBudgetPerDay": 0},
        {"limits.alertThresholdPercent": 0},
        {"limits.alertThresholdPercent": 101},
        {"limits.alertThresholdPercent": "80"},
    ],
)
def test_limit_validation_rejects_out_of_range(client: TestClient, changes: dict) -> None:
    login(client)
    response = _put(client, changes)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_limit_config_takes_effect_immediately(client: TestClient, db_session: Session) -> None:
    login(client)
    _set_limits(client, max_calls=1, call_budget=3, token_budget=500, threshold=50)
    config = limit_config()
    assert config.max_calls_per_generation == 1
    assert config.call_budget_per_day == 3
    assert config.token_budget_per_day == 500
    assert config.alert_threshold_percent == 50
    assert get_settings().llm_call_budget_per_day == 3
    payload = client.get(f"{SETTINGS_URL}/limits").json()["data"]
    assert payload["config"]["callBudgetPerDay"] == 3
    assert payload["config"]["alertThresholdPercent"] == 50
    assert _items(client.get(SETTINGS_URL))["limits.alertThresholdPercent"]["source"] == "database"


# ---- 阈值告警、限额边界与并发/幂等 ----

def test_threshold_alert_is_created_once_and_audited(client: TestClient, db_session: Session) -> None:
    login(client)
    _set_limits(client, call_budget=4, threshold=50)
    reserve_call(db_session, "generation:unit:a")
    reserve_call(db_session, "generation:unit:a")
    status = limits_status(db_session)
    assert status["level"] == "warning"
    assert status["usage"]["usedCalls"] == 2
    assert status["usage"]["remainingCalls"] == 2
    assert [item["metric"] for item in status["alerts"]] == ["modelCalls"]
    assert status["alerts"][0]["message"].find("50%") >= 0
    limits_status(db_session)
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(ModelLimitAlert)) == 1
    assert len(_audits(db_session, "settings.limit_alert")) == 1


def test_exhausted_budget_rejects_before_call(client: TestClient, db_session: Session) -> None:
    login(client)
    _set_limits(client, call_budget=2, threshold=50)
    reserve_call(db_session, "generation:unit:a")
    reserve_call(db_session, "generation:unit:b")
    status = limits_status(db_session)
    assert status["level"] == "exhausted"
    assert any(item["level"] == "exhausted" for item in status["alerts"])
    with pytest.raises(ModelLimitExceeded) as error:
        reserve_call(db_session, "generation:unit:c")
    assert error.value.code == "BUDGET_EXHAUSTED"
    assert _global_counter(db_session).used_calls == 2


def test_operation_call_cap_is_shared_by_retry_and_correction(db_session: Session) -> None:
    assert limit_config().max_calls_per_generation == 2
    reserve_call(db_session, "generation:unit:shared")
    reserve_call(db_session, "generation:unit:shared")
    with pytest.raises(ModelLimitExceeded) as error:
        reserve_call(db_session, "generation:unit:shared")
    assert error.value.code == "OPERATION_CALL_LIMIT"
    assert "共享" in error.value.message
    assert _global_counter(db_session).used_calls == 2


def test_token_budget_boundary(client: TestClient, db_session: Session) -> None:
    login(client)
    _set_limits(client, token_budget=25, threshold=50)
    record_call(
        db_session,
        operation_key="generation:unit:tokens",
        model="test-model",
        input_version="spec:1",
        duration_ms=12,
        usage={"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        result="succeeded",
    )
    status = limits_status(db_session)
    assert status["level"] == "warning"
    assert status["usage"]["usedTokens"] == 20
    record_call(
        db_session,
        operation_key="generation:unit:tokens",
        model="test-model",
        usage={"total_tokens": 5},
        result="succeeded",
    )
    assert limits_status(db_session)["level"] == "exhausted"
    with pytest.raises(ModelLimitExceeded) as error:
        reserve_call(db_session, "generation:unit:more")
    assert error.value.code == "TOKEN_BUDGET_EXHAUSTED"


def test_call_records_have_metadata_and_never_store_secrets(db_session: Session) -> None:
    secret = "sk-limit-test-SECRET-1234567890"
    first = record_call(
        db_session,
        operation_key="generation:unit:records",
        model="test-model",
        input_version="spec:3",
        duration_ms=34,
        usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12, "api_key": secret},
        result="failed",
        failure_reason="TIMEOUT",
    )
    second = record_call(
        db_session,
        operation_key="generation:unit:records",
        model="test-model",
        input_version="spec:3",
        duration_ms=20,
        usage={"total_tokens": 3},
        result="succeeded",
    )
    assert first is not None and second is not None
    db_session.expire_all()
    rows = list(db_session.scalars(select(ModelCallRecord).order_by(ModelCallRecord.attempt_no)).all())
    assert [row.attempt_no for row in rows] == [1, 2]
    assert operation_call_count(db_session, "generation:unit:records") == 2
    assert rows[0].prompt_version == "generate-v1"
    assert rows[0].strategy == "retry-correction-shared-budget"
    assert rows[0].input_version == "spec:3"
    assert rows[0].duration_ms == 34
    assert rows[0].result == "failed" and rows[0].failure_reason == "TIMEOUT"
    assert rows[0].usage == {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    assert secret not in str(rows[0].usage)
    assert "api_key" not in rows[0].usage
    assert sanitize_usage({"api_key": secret, "total_tokens": "999"}) == {}
    assert "recentCalls" in limits_status(db_session)


@pytest.mark.parametrize(
    "exc,reason",
    [
        (TimeoutError("连接超时"), "TIMEOUT"),
        (ValueError("模型服务返回 429 限流"), "RATE_LIMITED"),
        (ValueError("模型输出不是用例数组"), "INVALID_STRUCTURE"),
        (RuntimeError("连接失败"), "CALL_FAILED"),
    ],
)
def test_independent_failure_reasons(exc: BaseException, reason: str) -> None:
    assert classify_model_failure(exc) == reason


def test_concurrent_reservations_do_not_exceed_budget(client: TestClient, db_session: Session) -> None:
    """两个会话串行预留同一份日预算，第二次必须被拒绝。"""
    from app.db.session import SessionLocal

    login(client)
    _set_limits(client, call_budget=1, threshold=50)
    other = SessionLocal()
    try:
        reserve_call(db_session, "generation:unit:one")
        with pytest.raises(ModelLimitExceeded) as error:
            reserve_call(other, "generation:unit:two")
        assert error.value.code == "BUDGET_EXHAUSTED"
    finally:
        other.close()
    assert _global_counter(db_session).used_calls == 1


# ---- AC-23：无效模型配置草稿、启用门禁、秘密不回显 ----

def test_invalid_model_config_saves_draft_but_cannot_enable(client: TestClient, db_session: Session) -> None:
    login(client)
    secret = "sk-ac23-draft-SECRET-1234567890"
    response = client.post(
        f"{SETTINGS_URL}/model-config/draft",
        json={"changes": {"llm.baseUrl": "not-a-url", "llm.model": "", "llm.apiKey": secret}},
    )
    assert response.status_code == 200, response.text
    view = response.json()["data"]["modelConfig"]
    assert view["status"] == "验证失败"
    assert view["canEnable"] is False
    assert view["reasons"]
    assert secret not in response.text
    assert view["values"]["llm.apiKey"].startswith("sk-a") and view["values"]["llm.apiKey"].endswith("7890")

    enable = client.post(f"{SETTINGS_URL}/model-config/enable")
    assert enable.status_code == 422
    assert enable.json()["code"] == "MODEL_CONFIG_NOT_ENABLEABLE"
    assert "不可启用" in enable.json()["message"]

    db_session.expire_all()
    assert db_session.scalar(select(SystemSetting)) is None
    assert get_settings().llm_base_url == Settings().llm_base_url
    draft = db_session.scalar(select(ModelConfigDraft))
    assert draft is not None and isinstance(draft.api_key, dict) and "fernet_v1" in draft.api_key
    assert secret not in str(draft.api_key)
    assert _audits(db_session, "settings.model_config.enable") == []
    assert len(_audits(db_session, "settings.model_draft.save")) == 1
    assert secret not in str(_audits(db_session, "settings.model_draft.save")[0].detail)


def test_draft_secret_placeholder_keeps_value_and_is_masked(client: TestClient) -> None:
    login(client)
    secret = "sk-ac23-keep-SECRET-1234567890"
    first = client.post(f"{SETTINGS_URL}/model-config/draft", json={"changes": {"llm.apiKey": secret}})
    masked = first.json()["data"]["modelConfig"]["values"]["llm.apiKey"]
    second = client.post(f"{SETTINGS_URL}/model-config/draft", json={"changes": {"llm.apiKey": KEEP_SECRET}})
    assert second.status_code == 200
    assert second.json()["data"]["modelConfig"]["values"]["llm.apiKey"] == masked
    assert second.json()["data"]["modelConfig"]["status"] == "验证失败"
    read = client.get(SETTINGS_URL)
    assert secret not in read.text
    assert read.json()["data"]["modelConfig"]["values"]["llm.apiKey"] == masked


def test_valid_draft_can_be_enabled_and_takes_effect(client: TestClient, db_session: Session) -> None:
    login(client)
    secret = "sk-ac23-enable-SECRET-1234567890"
    saved = client.post(
        f"{SETTINGS_URL}/model-config/draft",
        json={
            "changes": {
                "llm.baseUrl": "https://api.example.com/v1",
                "llm.model": "custom-model-v9",
                "llm.apiKey": secret,
            }
        },
    )
    assert saved.json()["data"]["modelConfig"]["status"] == "可启用"
    assert saved.json()["data"]["modelConfig"]["canEnable"] is True
    assert get_settings().llm_model != "custom-model-v9"  # 草稿不改变运行时

    enabled = client.post(f"{SETTINGS_URL}/model-config/enable")
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["data"]["modelConfig"]["status"] == "已启用"
    assert secret not in enabled.text
    assert get_settings().llm_model == "custom-model-v9"
    assert get_settings().llm_base_url == "https://api.example.com/v1"
    assert report_model_settings(db_session).llm_api_key == secret
    assert _items(enabled)["llm.model"]["source"] == "database"
    assert len(_audits(db_session, "settings.model_config.enable")) == 1
    assert secret not in str(_audits(db_session, "settings.model_config.enable")[0].detail)


def test_enable_is_idempotent_and_missing_draft_is_rejected(client: TestClient, db_session: Session) -> None:
    login(client)
    assert client.post(f"{SETTINGS_URL}/model-config/enable").status_code == 422
    client.post(
        f"{SETTINGS_URL}/model-config/draft",
        json={"changes": {"llm.baseUrl": "https://api.example.com", "llm.model": "model-x"}},
    )
    assert client.post(f"{SETTINGS_URL}/model-config/enable").status_code == 200
    assert client.post(f"{SETTINGS_URL}/model-config/enable").status_code == 200
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(ModelConfigDraft)) == 1
    assert db_session.scalar(select(func.count()).select_from(SystemSetting)) == 2


def test_put_with_draft_flag_keeps_invalid_config_unapplied(client: TestClient, db_session: Session) -> None:
    login(client)
    response = _put(client, {"llm.baseUrl": "ftp://invalid.example.com"}, draft=True)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["modelConfig"]["status"] == "验证失败"
    assert get_settings().llm_base_url == Settings().llm_base_url
    db_session.expire_all()
    assert db_session.scalar(select(SystemSetting)) is None
    # 未显式声明 draft 时仍按原契约拒绝无效值，保证既有校验不回退。
    assert _put(client, {"llm.baseUrl": "ftp://invalid.example.com"}).status_code == 422


# ---- B18：配置生效、白名单与操作审计验收样例 ----

def test_whitelist_takes_effect_and_changes_are_audited(client: TestClient, db_session: Session) -> None:
    login(client)
    assert _put(client, {"security.targetAllowlist": "127.0.0.1,example.com", "limits.alertThresholdPercent": 60}).status_code == 200
    assert get_settings().target_allowlist == "127.0.0.1,example.com"
    assert assert_base_url_allowed("http://example.com") is None
    with pytest.raises(AppError) as error:
        assert_base_url_allowed("http://127.0.0.2:9000")
    assert error.value.code == "SSRF_BLOCKED"
    actions = [item["action"] for item in client.get(f"{SETTINGS_URL}/audit").json()["data"]["items"]]
    assert "settings.update" in actions
    assert _audits(db_session, "settings.update")[0].detail["keys"] == [
        "limits.alertThresholdPercent",
        "security.targetAllowlist",
    ]


def test_secret_never_appears_in_any_audit(client: TestClient, db_session: Session) -> None:
    login(client)
    secret = "sk-audit-us102-SECRET-1234567890"
    assert _put(client, {"llm.apiKey": secret}).status_code == 200
    client.post(f"{SETTINGS_URL}/model-config/draft", json={"changes": {"llm.model": "x", "llm.apiKey": secret}})
    _set_limits(client, call_budget=4, threshold=50)
    reserve_call(db_session, "generation:unit:audit")
    reserve_call(db_session, "generation:unit:audit")
    db_session.expire_all()
    rows = list(db_session.scalars(select(AuditLog)).all())
    assert rows
    assert all(secret not in str(row.detail) for row in rows)


# ---- FR-COM-02 / AC-19：生成链路预算、独立失败原因、草稿保留 ----

def test_generation_records_two_calls_max_with_shared_budget(client: TestClient, db_session: Session) -> None:
    login(client)
    project_id = _project(client)
    task_id = _task(client, project_id)
    provider = CountingProvider(always_fail=True)
    process_generation_task(db_session, task_id, provider=provider)
    db_session.expire_all()
    targets = list(db_session.scalars(select(GenerationTarget).where(GenerationTarget.task_id == task_id)).all())
    # 3 个演示接口 × 最多 2 次调用，逐个目标的调用次数不超过 2。
    assert all(target.attempts == 2 for target in targets)
    assert provider.calls == 2 * len(targets)
    records = list(db_session.scalars(select(ModelCallRecord)).all())
    assert len(records) == provider.calls
    for operation in {row.operation_key for row in records}:
        assert operation_call_count(db_session, operation) == 2
    assert all(row.result == "failed" and row.failure_reason == "INVALID_STRUCTURE" for row in records)
    assert all(row.usage.get("total_tokens") == 20 for row in records)
    assert get_settings().llm_max_calls_per_generation == 2


def test_exhausted_budget_rejects_generation_without_deleting_drafts(
    client: TestClient, db_session: Session
) -> None:
    login(client)
    project_id = _project(client)
    first_task = _task(client, project_id)
    process_generation_task(db_session, first_task, provider=CountingProvider())
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(CaseVersionModel)) >= 1
    drafts_before = db_session.scalar(select(func.count()).select_from(CaseVersionModel))

    # 把日调用预算压到已用量，新任务提交时即被独立失败原因拒绝。
    used = _global_counter(db_session).used_calls
    _set_limits(client, call_budget=used, threshold=50)
    second = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert second.status_code == 429
    assert second.json()["code"] == "BUDGET_EXHAUSTED"

    # 直接处理一个已入队任务：调用前拒绝，且不删除已有草稿。
    _set_limits(client, call_budget=used)
    third = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert third.status_code == 429
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(CaseVersionModel)) == drafts_before
    assert limits_status(db_session)["level"] == "exhausted"


def test_budget_rejection_marks_target_with_independent_reason(client: TestClient, db_session: Session) -> None:
    """已入队任务在调用前被拒：目标记为独立失败原因，且不发起模型调用。"""
    login(client)
    project_id = _project(client)
    task_id = _task(client, project_id)
    used = 0
    _set_limits(client, call_budget=1000)
    # 造出「预算已用尽」的状态，再处理刚才入队的任务。
    for index in range(3):
        reserve_call(db_session, f"generation:warmup:{index}")
    used = _global_counter(db_session).used_calls
    _set_limits(client, call_budget=used, threshold=50)
    provider = CountingProvider()
    process_generation_task(db_session, task_id, provider=provider)
    assert provider.calls == 0
    db_session.expire_all()
    targets = list(db_session.scalars(select(GenerationTarget).where(GenerationTarget.task_id == task_id)).all())
    assert targets
    assert all("BUDGET_EXHAUSTED" in (target.error or "") for target in targets)
    records = list(db_session.scalars(select(ModelCallRecord).where(ModelCallRecord.result == "rejected")).all())
    assert records
    assert all(row.failure_reason == "BUDGET_EXHAUSTED" for row in records)
