"""US-07.2 端到端验证：pytest 基线校验 + 审核门禁接入（真实 Postgres + 登录态）。

与 ``test_pytest_validation.py``（纯静态单测）互补，本文件走 HTTP API + 数据库，覆盖：
- ``/pytest/validate`` 免登录校验（正向 / 语法 / 引用 / 空断言 / 模板变量 / 多问题）
- ``/pytest/baseline-gate`` 未登录 401、放行/拦截决策、审计留痕
- 审核流强制门禁：submit / approve 携带问题草稿被 422 拦截，用例状态不变
- 修改后需重新审核：confirmed 版本编辑回到 pending_review，门禁对新版本仍生效

运行（数据库地址可由环境变量覆盖，见 conftest.py）：

    DATABASE_URL=postgresql+psycopg://zhitest:zhitest@127.0.0.1:5433/zhitest_test \
        .venv/Scripts/python.exe -m pytest tests/test_pytest_baseline_e2e.py -q
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from app.models.audit import AuditLog  # noqa: E402
from app.modules.testing.pytest_validator import (  # noqa: E402
    CODE_EMPTY_ASSERTION,
    CODE_MISSING_ASSERTION,
    CODE_SYNTAX_ERROR,
    CODE_UNDECLARED_VARIABLE,
    CODE_UNDEFINED_NAME,
)
from app.modules.testing.service import process_generation_task  # noqa: E402
from tests.helpers import login  # noqa: E402

VALID_DRAFT = """
def test_discount():
    price = 100
    result = price * 0.8
    assert result == 80
"""

# 同时命中三类拦截：空断言 / 未声明模板变量 / 未定义引用
BLOCKING_DRAFT = """
def test_multi():
    assert True
    url = "/x/{{token}}"
    assert undefined_fn() == 1
"""


def _project(client: TestClient, name: str = "门禁验收项目") -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "description": "US-07.2 端到端验收",
            "baseUrl": "http://127.0.0.1:9000",
            "envLabel": "测试",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _draft_version(client: TestClient, project_id: str, db_session: Session) -> str:
    """走 Mock 生成链路产出一条 draft 用例版本，返回版本 id。"""
    loaded = client.post(f"/api/v1/projects/{project_id}/contract/demo")
    assert loaded.status_code == 200, loaded.text
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    task_id = uuid.UUID(created.json()["data"]["id"])
    process_generation_task(db_session, task_id)
    cases = client.get(f"/api/v1/projects/{project_id}/cases", params={"reviewStatus": "draft"})
    assert cases.status_code == 200, cases.text
    items = cases.json()["data"]["items"]
    assert items, "生成任务未产出草稿用例"
    return items[0]["id"]


def _status(client: TestClient, version_id: str) -> str:
    response = client.get(f"/api/v1/case-versions/{version_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]["reviewStatus"]


def _baseline_audits(db_session: Session, stage: str | None = None) -> list[AuditLog]:
    rows = list(db_session.scalars(select(AuditLog).where(AuditLog.action == "pytest.baseline_check")))
    if stage is None:
        return rows
    return [row for row in rows if (row.detail or {}).get("stage") == stage]


@pytest.mark.parametrize(
    "draft,expected_codes,valid",
    [
        (VALID_DRAFT, set(), True),
        ("def test_broken(:\n    assert True\n", {CODE_SYNTAX_ERROR}, False),
        (
            "def test_ref():\n    value = missing_helper(1)\n    assert value == 1\n",
            {CODE_UNDEFINED_NAME},
            False,
        ),
        (
            'def test_var():\n    url = "/x/{{token}}"\n    assert "token" in url\n',
            {CODE_UNDECLARED_VARIABLE},
            False,
        ),
        ("def test_empty():\n    assert True\n", {CODE_EMPTY_ASSERTION}, False),
        ("def test_none():\n    value = 1\n", {CODE_MISSING_ASSERTION}, False),
        (
            BLOCKING_DRAFT,
            {CODE_EMPTY_ASSERTION, CODE_UNDECLARED_VARIABLE, CODE_UNDEFINED_NAME},
            False,
        ),
    ],
)
def test_validate_endpoint_is_public_and_reports_issues(
    client: TestClient, draft: str, expected_codes: set[str], valid: bool
) -> None:
    """纯校验端点免登录，且不静默丢弃多条问题。"""
    response = client.post("/api/v1/pytest/validate", json={"code": draft})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["valid"] is valid
    codes = {issue["code"] for issue in data["issues"]}
    assert expected_codes <= codes, f"期望 {expected_codes}，实际 {codes}"


def test_baseline_gate_requires_login(client: TestClient) -> None:
    response = client.post("/api/v1/pytest/baseline-gate", json={"code": VALID_DRAFT})
    assert response.status_code == 401, response.text


def test_baseline_gate_pass_decision_and_audit(client: TestClient, db_session: Session) -> None:
    login(client)
    response = client.post("/api/v1/pytest/baseline-gate", json={"code": VALID_DRAFT})
    assert response.status_code == 200, response.text
    decision = response.json()["data"]
    assert decision["allowed"] is True
    assert decision["decision"] == "pass"
    assert decision["codes"] == []
    assert any(
        (row.detail or {}).get("decision") == "pass" for row in _baseline_audits(db_session)
    ), "放行决策未写入审计日志"


def test_baseline_gate_block_decision_and_audit(client: TestClient, db_session: Session) -> None:
    login(client)
    response = client.post("/api/v1/pytest/baseline-gate", json={"code": BLOCKING_DRAFT})
    assert response.status_code == 200, response.text
    decision = response.json()["data"]
    assert decision["allowed"] is False
    assert decision["decision"] == "block"
    assert CODE_EMPTY_ASSERTION in decision["codes"]
    assert CODE_UNDECLARED_VARIABLE in decision["codes"]
    assert any(
        (row.detail or {}).get("decision") == "block" for row in _baseline_audits(db_session)
    ), "拦截决策未写入审计日志"


def test_submit_with_blocking_draft_is_rejected(client: TestClient, db_session: Session) -> None:
    """有问题的草稿提交审核必须被拦截，且用例状态不变。"""
    project_id = _project(client, "提交拦截")
    version_id = _draft_version(client, project_id, db_session)
    response = client.post(
        f"/api/v1/case-versions/{version_id}/submit",
        json={"pytestCode": BLOCKING_DRAFT},
    )
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["details"]["stage"] == "submit"
    assert CODE_EMPTY_ASSERTION in body["details"]["codes"]
    assert body["details"]["issues"], "拦截响应未返回结构化问题列表"
    assert _status(client, version_id) == "draft"
    assert _baseline_audits(db_session, "submit"), "拦截留痕被异常回滚吞掉了"


def test_submit_with_valid_draft_succeeds(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "提交放行")
    version_id = _draft_version(client, project_id, db_session)
    response = client.post(
        f"/api/v1/case-versions/{version_id}/submit",
        json={"pytestCode": VALID_DRAFT, "declaredVariables": []},
    )
    assert response.status_code == 200, response.text
    assert _status(client, version_id) == "pending_review"


def test_approve_with_blocking_draft_is_rejected(client: TestClient, db_session: Session) -> None:
    """通过审核同样受门禁约束；拦截后状态仍是 pending_review。"""
    project_id = _project(client, "通过拦截")
    version_id = _draft_version(client, project_id, db_session)
    submitted = client.post(f"/api/v1/case-versions/{version_id}/submit")
    assert submitted.status_code == 200, submitted.text
    response = client.post(
        f"/api/v1/case-versions/{version_id}/approve",
        json={"pytestCode": BLOCKING_DRAFT},
    )
    assert response.status_code == 422, response.text
    assert response.json()["details"]["stage"] == "approve"
    assert _status(client, version_id) == "pending_review"
    assert _baseline_audits(db_session, "approve"), "approve 阶段的拦截留痕缺失"


def test_approve_with_valid_draft_succeeds(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "通过放行")
    version_id = _draft_version(client, project_id, db_session)
    assert client.post(f"/api/v1/case-versions/{version_id}/submit").status_code == 200
    response = client.post(
        f"/api/v1/case-versions/{version_id}/approve",
        json={"pytestCode": VALID_DRAFT},
    )
    assert response.status_code == 200, response.text
    assert _status(client, version_id) == "confirmed"


def test_edit_confirmed_requires_revalidation(client: TestClient, db_session: Session) -> None:
    """修改已确认用例后回到待审核，且门禁对新版本仍然生效。"""
    project_id = _project(client, "修改后重审")
    version_id = _draft_version(client, project_id, db_session)
    assert client.post(f"/api/v1/case-versions/{version_id}/submit").status_code == 200
    assert client.post(f"/api/v1/case-versions/{version_id}/approve").status_code == 200
    assert _status(client, version_id) == "confirmed"

    # US-03.2：只改名称属非可执行内容，不会产生新版本；
    # 要触发"重新审核"必须改可执行内容，这里追加一条断言。
    detail = client.get(f"/api/v1/case-versions/{version_id}")
    assert detail.status_code == 200, detail.text
    changed_assertions = list(detail.json()["data"]["assertions"]) + [
        {"type": "statusCode", "expected": 201}
    ]
    edited = client.post(
        f"/api/v1/case-versions/{version_id}/edit",
        json={"assertions": changed_assertions},
    )
    assert edited.status_code == 200, edited.text
    data = edited.json()["data"]
    assert data["reviewStatus"] == "pending_review"
    assert data["versionNumber"] == 2
    new_version_id = data["id"]

    blocked = client.post(
        f"/api/v1/case-versions/{new_version_id}/approve",
        json={"pytestCode": BLOCKING_DRAFT},
    )
    assert blocked.status_code == 422, blocked.text
    assert _status(client, new_version_id) == "pending_review"


def test_draft_persisted_on_submit_and_gates_approve_without_payload(
    client: TestClient, db_session: Session
) -> None:
    """草稿落库后，approve 即使不再传参也必须复检——门禁不依赖调用方自觉。"""
    project_id = _project(client, "草稿落库")
    version_id = _draft_version(client, project_id, db_session)
    submitted = client.post(
        f"/api/v1/case-versions/{version_id}/submit",
        json={"pytestCode": VALID_DRAFT},
    )
    assert submitted.status_code == 200, submitted.text

    detail = client.get(f"/api/v1/case-versions/{version_id}")
    assert detail.json()["data"]["pytestCode"] == VALID_DRAFT, "草稿未随版本持久化"

    # 模拟库内草稿被改成有问题的内容（例如生成侧回填了新草稿）
    from app.models.testing import TestCaseVersion

    version = db_session.get(TestCaseVersion, uuid.UUID(version_id))
    assert version is not None
    version.pytest_code = BLOCKING_DRAFT
    db_session.commit()

    blocked = client.post(f"/api/v1/case-versions/{version_id}/approve")
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["details"]["stage"] == "approve"
    assert _status(client, version_id) == "pending_review"


def test_batch_draft_approval_rolls_back_on_blocked_pytest(client: TestClient, db_session: Session) -> None:
    from app.models.testing import TestCaseVersion

    project_id = _project(client)
    first_id = _draft_version(client, project_id, db_session)
    cases_url = f"/api/v1/projects/{project_id}/cases"
    drafts = client.get(cases_url, params={"reviewStatus": "draft"}).json()["data"]["items"]
    blocked_id = next(item["id"] for item in drafts if item["id"] != first_id)
    version = db_session.get(TestCaseVersion, uuid.UUID(blocked_id))
    version.pytest_code = BLOCKING_DRAFT
    db_session.commit()

    batch_url = f"/api/v1/projects/{project_id}/reviews/batch"
    body = {"action": "submit_and_approve", "versionIds": [first_id, blocked_id]}
    blocked = client.post(batch_url, json=body)
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["details"]["versionId"] == blocked_id
    assert _status(client, first_id) == _status(client, blocked_id) == "draft"
    assert len(_baseline_audits(db_session, "submit")) == 1

    db_session.refresh(version)
    version.pytest_code = VALID_DRAFT
    db_session.commit()
    approved = client.post(batch_url, json=body)
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["count"] == 2
    confirmed = client.get(cases_url, params={"reviewStatus": "confirmed"}).json()["data"]["items"]
    assert {item["id"] for item in confirmed} == {first_id, blocked_id}
    for item in confirmed:
        assert {event["action"] for event in item["events"]} == {"submit", "approve"}


def test_edit_replaces_draft_and_new_version_is_gated(client: TestClient, db_session: Session) -> None:
    """修改时替换草稿：新版本继承替换后的草稿，且回到待审核受门禁约束。"""
    project_id = _project(client, "替换草稿")
    version_id = _draft_version(client, project_id, db_session)
    assert (
        client.post(
            f"/api/v1/case-versions/{version_id}/submit", json={"pytestCode": VALID_DRAFT}
        ).status_code
        == 200
    )
    assert client.post(f"/api/v1/case-versions/{version_id}/approve").status_code == 200

    edited = client.post(
        f"/api/v1/case-versions/{version_id}/edit",
        json={"pytestCode": BLOCKING_DRAFT},
    )
    assert edited.status_code == 200, edited.text
    data = edited.json()["data"]
    assert data["pytestCode"] == BLOCKING_DRAFT, "修改未替换草稿"
    assert data["reviewStatus"] == "pending_review"

    blocked = client.post(f"/api/v1/case-versions/{data['id']}/approve")
    assert blocked.status_code == 422, blocked.text
    assert CODE_EMPTY_ASSERTION in blocked.json()["details"]["codes"]


def test_case_without_pytest_draft_keeps_original_review_behavior(
    client: TestClient, db_session: Session
) -> None:
    """存量 HTTP 用例没有 pytest 草稿，审核行为必须与改动前一致（不误伤）。"""
    project_id = _project(client, "存量用例")
    version_id = _draft_version(client, project_id, db_session)
    assert client.post(f"/api/v1/case-versions/{version_id}/submit").status_code == 200
    assert _status(client, version_id) == "pending_review"
    assert client.post(f"/api/v1/case-versions/{version_id}/approve").status_code == 200
    assert _status(client, version_id) == "confirmed"
