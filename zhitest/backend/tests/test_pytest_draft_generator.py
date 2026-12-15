"""US-07.1 补位：接口用例 → pytest 草稿生成器测试。

覆盖：
- 生成代码可被 US-07.2 校验器直接放行（非恒真 assert、模板变量已登记）
- 四类断言（statusCode / jsonType / equals / range）渲染正确
- 无断言时回落为状态码范围断言，不产生空断言
- 端点：生成草稿落库 → 审计留痕 → submit 通过门禁；改坏草稿后被门禁拦截
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from app.models.audit import AuditLog  # noqa: E402
from app.modules.testing.pytest_generator import (  # noqa: E402
    collect_template_variables,
    generate_pytest_draft,
)
from app.modules.testing.pytest_validator import validate_pytest_draft  # noqa: E402
from app.modules.testing.service import process_generation_task  # noqa: E402
from tests.helpers import login  # noqa: E402

BLOCKING_DRAFT = """
def test_bad():
    assert True
"""


def _version(**overrides: object) -> SimpleNamespace:
    base = dict(
        name="查询商品列表",
        method="GET",
        relative_path="/api/products/{{product_id}}",
        headers={"X-Trace": "{{trace}}"},
        query={"page": 1},
        path_params={},
        body=None,
        timeout_seconds=30,
        assertions=[
            {"type": "statusCode", "expected": 200},
            {"type": "jsonType", "path": "$.items", "expected": "array"},
            {"type": "equals", "path": "$.items[0].name", "expected": "示例商品"},
            {"type": "range", "path": "$.total", "minimum": 1, "maximum": 100},
        ],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_generated_draft_passes_baseline_validator() -> None:
    code, declared = generate_pytest_draft(_version())
    report = validate_pytest_draft(code, declared_variables=declared)
    assert report.valid, [issue.message for issue in report.issues]
    assert declared == ["product_id", "trace"]

    assert "requests.request(" in code
    assert "method='GET'" in code
    assert "assert response.status_code == 200" in code
    assert "assert isinstance(payload['items'], list)" in code
    assert "assert payload['items'][0]['name'] == '示例商品'" in code
    assert "assert 1 <= payload['total'] and payload['total'] <= 100" in code
    assert "{{product_id}}" in code


def test_template_variables_are_collected_from_nested_body() -> None:
    names = collect_template_variables(
        "/a/{{first}}",
        {"X-Token": "{{auth}}"},
        {"nested": [{"value": "{{ second }}"}], "plain": 3},
    )
    assert names == ["auth", "first", "second"]


def test_no_assertions_falls_back_to_status_range_assert() -> None:
    code, declared = generate_pytest_draft(_version(assertions=[], headers={}, query={}, relative_path="/ping"))
    assert declared == []
    assert "assert 200 <= response.status_code < 600" in code
    assert validate_pytest_draft(code, declared_variables=declared).valid


def test_post_body_is_rendered_only_for_write_methods() -> None:
    post_code, _ = generate_pytest_draft(_version(method="POST", relative_path="/api/products", body={"name": "n"}))
    assert "json={'name': 'n'}" in post_code
    get_code, _ = generate_pytest_draft(_version(method="GET", relative_path="/api/products", body={"name": "n"}))
    assert "json=" not in get_code


def _project(client: TestClient, name: str) -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "US-07.1 生成器验收", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _draft_version(client: TestClient, project_id: str, db_session: Session) -> str:
    loaded = client.post(f"/api/v1/projects/{project_id}/contract/demo")
    assert loaded.status_code == 200, loaded.text
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    cases = client.get(f"/api/v1/projects/{project_id}/cases", params={"reviewStatus": "draft"})
    assert cases.status_code == 200, cases.text
    items = cases.json()["data"]["items"]
    assert items
    return items[0]["id"]


def test_endpoint_generates_persists_and_passes_gate(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, f"US-07.1 生成验收-{uuid.uuid4().hex[:6]}")
    version_id = _draft_version(client, project_id, db_session)

    generated = client.post(f"/api/v1/case-versions/{version_id}/pytest-draft")
    assert generated.status_code == 200, generated.text
    data = generated.json()["data"]
    assert data["id"] == version_id
    assert "def test_generated_case():" in data["pytestCode"]
    assert isinstance(data["declaredVariables"], list)

    # 落库可查
    detail = client.get(f"/api/v1/case-versions/{version_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["pytestCode"] == data["pytestCode"]

    # 生成草稿后 submit 走同一条门禁且放行
    submitted = client.post(f"/api/v1/case-versions/{version_id}/submit")
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["data"]["reviewStatus"] == "pending_review"

    audits = list(db_session.scalars(select(AuditLog).where(AuditLog.action == "pytest.draft_generated")))
    assert any((row.detail or {}).get("versionId") == version_id for row in audits)


def test_edited_bad_draft_is_blocked_by_gate(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, f"US-07.1 门禁联动-{uuid.uuid4().hex[:6]}")
    version_id = _draft_version(client, project_id, db_session)
    assert client.post(f"/api/v1/case-versions/{version_id}/pytest-draft").status_code == 200

    bad = client.post(f"/api/v1/case-versions/{version_id}/edit", json={"pytestCode": BLOCKING_DRAFT})
    assert bad.status_code == 200, bad.text
    bad_id = bad.json()["data"]["id"]

    blocked = client.post(f"/api/v1/case-versions/{bad_id}/submit")
    assert blocked.status_code == 422, blocked.text
    assert "EMPTY_ASSERTION" in (blocked.json().get("details") or {}).get("codes", [])


def test_confirmed_or_pytest_version_cannot_generate_again(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, f"US-07.1 状态限制-{uuid.uuid4().hex[:6]}")
    version_id = _draft_version(client, project_id, db_session)
    assert client.post(f"/api/v1/case-versions/{version_id}/pytest-draft").status_code == 200
    assert client.post(f"/api/v1/case-versions/{version_id}/submit").status_code == 200
    assert client.post(f"/api/v1/case-versions/{version_id}/approve").status_code == 200

    again = client.post(f"/api/v1/case-versions/{version_id}/pytest-draft")
    assert again.status_code == 409, again.text


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_write_methods_still_generate_valid_draft(method: str) -> None:
    code, declared = generate_pytest_draft(
        _version(
            method=method,
            relative_path="/api/products/{{id}}",
            headers={},
            body={"name": "{{name}}"},
            assertions=[{"type": "statusCode", "expected": 201}],
        )
    )
    assert declared == ["id", "name"]
    assert validate_pytest_draft(code, declared_variables=declared).valid
