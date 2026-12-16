"""AC-02 / Issue #13 边界验收：OpenAPI 导入的 300/301 上限、文件与 URL 预览确认、
Swagger 2.0 / OpenAPI 3.x、混合文档字段位置与已有状态保持。

本文件只增加验收断言，不改动任何生产代码；用例不访问外网，URL 导入通过
monkeypatch 替换抓取函数，数据库沿用仓库既有的 conftest 夹具。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.modules.testing.service import process_generation_task
from tests.helpers import login

IMPORT_LIMIT = 300

OPENAPI3 = json.dumps(
    {
        "openapi": "3.0.3",
        "info": {"title": "ac02", "version": "1"},
        "paths": {
            "/api/items": {
                "get": {"summary": "列表", "responses": {"200": {"description": "ok"}}},
            },
            "/api/orders": {
                "post": {"summary": "下单", "responses": {"201": {"description": "created"}}},
            },
        },
    },
    ensure_ascii=False,
)

SWAGGER2 = json.dumps(
    {
        "swagger": "2.0",
        "info": {"title": "ac02-legacy", "version": "1"},
        "basePath": "/v2",
        "paths": {
            "/pets": {
                "get": {
                    "summary": "列表",
                    "parameters": [{"name": "limit", "in": "query", "type": "integer"}],
                    "responses": {"200": {"description": "ok", "schema": {"type": "array"}}},
                }
            }
        },
        "definitions": {},
    },
    ensure_ascii=False,
)


def _project(client: TestClient, name: str) -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "AC-02 验收", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _bulk_document(count: int, *, swagger2: bool = False) -> str:
    """生成 count 个互不重复的接口，避免字典键去重影响边界计数。"""
    paths: dict[str, Any] = {
        f"/bulk/item-{index:04d}": {
            "get": {"summary": f"接口 {index}", "responses": {"200": {"description": "ok"}}}
        }
        for index in range(count)
    }
    if swagger2:
        document = {"swagger": "2.0", "info": {"title": "ac02-bulk", "version": "1"}, "paths": paths}
    else:
        document = {"openapi": "3.0.3", "info": {"title": "ac02-bulk", "version": "1"}, "paths": paths}
    return json.dumps(document, ensure_ascii=False)


def _seed_cases(client: TestClient, db_session: Session, root: str) -> None:
    task = client.post(f"{root}/generation-tasks")
    assert task.status_code == 202, task.text
    process_generation_task(db_session, uuid.UUID(task.json()["data"]["id"]))


def test_ac02_300_endpoints_preview_and_confirm(client: TestClient, db_session: Session) -> None:
    """边界内：正好 300 个接口可预览、可确认、全部落库。"""
    root = f"/api/v1/projects/{_project(client, 'ac02-300')}"
    document = _bulk_document(IMPORT_LIMIT)

    preview = client.post(f"{root}/openapi/preview", json={"document": document})
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert len(data["endpoints"]) == IMPORT_LIMIT
    assert data["errors"] == []
    assert len(data["diff"]["added"]) == IMPORT_LIMIT

    confirmed = client.post(f"{root}/openapi/confirm", json={"document": document})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"] == {"saved": IMPORT_LIMIT, "disabled": 0, "errors": []}
    endpoints = client.get(f"{root}/endpoints").json()["data"]["items"]
    assert len(endpoints) == IMPORT_LIMIT
    assert {item["path"] for item in endpoints} == {f"/bulk/item-{i:04d}" for i in range(IMPORT_LIMIT)}


@pytest.mark.parametrize("swagger2", [False, True], ids=["openapi3", "swagger2"])
def test_ac02_301_endpoints_are_rejected_and_state_is_unchanged(
    client: TestClient, db_session: Session, swagger2: bool
) -> None:
    """边界外：301 个接口在预览与确认两侧都被拒，且不改动已有接口与用例。"""
    root = f"/api/v1/projects/{_project(client, 'ac02-301-' + str(swagger2))}"
    assert client.post(f"{root}/openapi/confirm", json={"document": SWAGGER2}).status_code == 200
    _seed_cases(client, db_session, root)
    before_endpoints = client.get(f"{root}/endpoints").json()["data"]
    before_cases = client.get(f"{root}/cases").json()["data"]

    document = _bulk_document(IMPORT_LIMIT + 1, swagger2=swagger2)
    preview = client.post(f"{root}/openapi/preview", json={"document": document})
    assert preview.status_code == 422, preview.text
    assert preview.json()["code"] == "VALIDATION_ERROR"
    assert "单次最多导入 300 个接口" in preview.json()["message"]

    confirmed = client.post(f"{root}/openapi/confirm", json={"document": document})
    assert confirmed.status_code == 422, confirmed.text
    assert confirmed.json()["code"] == "VALIDATION_ERROR"
    assert "单次最多导入 300 个接口" in confirmed.json()["message"]
    assert client.get(f"{root}/endpoints").json()["data"] == before_endpoints
    assert client.get(f"{root}/cases").json()["data"] == before_cases


@pytest.mark.parametrize(
    "document,expected",
    [
        (OPENAPI3, {("GET", "/api/items"), ("POST", "/api/orders")}),
        (SWAGGER2, {("GET", "/v2/pets")}),
    ],
    ids=["openapi3", "swagger2"],
)
def test_ac02_file_preview_and_confirm_for_both_versions(
    client: TestClient, db_session: Session, document: str, expected: set[tuple[str, str]]
) -> None:
    """文件导入：Swagger 2.0 与 OpenAPI 3.x 都能预览与确认，2.0 的 basePath 并入路径。"""
    root = f"/api/v1/projects/{_project(client, 'ac02-file-' + str(len(expected)))}"
    preview = client.post(f"{root}/openapi/preview", json={"document": document})
    assert preview.status_code == 200, preview.text
    assert {(item["method"], item["path"]) for item in preview.json()["data"]["endpoints"]} == expected

    confirmed = client.post(f"{root}/openapi/confirm", json={"document": document})
    assert confirmed.status_code == 200, confirmed.text
    stored = client.get(f"{root}/endpoints").json()["data"]["items"]
    assert {(item["method"], item["path"]) for item in stored} == expected


def test_ac02_url_preview_can_confirm_swagger2(client: TestClient, monkeypatch) -> None:
    """URL 导入：抓取的 Swagger 2.0 文档可预览、可原样确认。"""
    root = f"/api/v1/projects/{_project(client, 'ac02-url')}"
    url = "https://example.com/swagger.json"

    def fetch(requested_url: str) -> str:
        assert requested_url == url
        return SWAGGER2

    monkeypatch.setattr("app.api.v1.platform.fetch_openapi_document", fetch)
    preview = client.post(f"{root}/openapi/preview-url", json={"url": url})
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["document"] == SWAGGER2
    assert data["endpoints"][0]["path"] == "/v2/pets"
    assert data["diff"] == {"added": [{"method": "GET", "path": "/v2/pets"}], "changed": [], "missing": []}
    assert client.get(f"{root}/endpoints").json()["data"]["items"] == []

    confirmed = client.post(f"{root}/openapi/confirm", json={"document": data["document"]})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["saved"] == 1


def test_ac02_mixed_document_reports_locations_and_preserves_state(
    client: TestClient, db_session: Session
) -> None:
    """混合有效/无效：显示字段位置，确认时整批拒绝，已有接口与用例状态保持原样。"""
    root = f"/api/v1/projects/{_project(client, 'ac02-mixed')}"
    assert client.post(f"{root}/openapi/confirm", json={"document": OPENAPI3}).status_code == 200
    _seed_cases(client, db_session, root)
    before_endpoints = client.get(f"{root}/endpoints").json()["data"]
    before_cases = client.get(f"{root}/cases").json()["data"]
    assert before_cases["items"]

    mixed = json.loads(OPENAPI3)
    mixed["paths"]["/broken"] = {
        "post": "invalid",
        "head": {"summary": "不支持的方法", "responses": {"200": {"description": "ok"}}},
    }
    document = json.dumps(mixed, ensure_ascii=False)

    preview = client.post(f"{root}/openapi/preview", json={"document": document})
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert len(data["endpoints"]) == 2  # /broken 下的两种错误定义都不会产出可导入接口
    assert data["diff"] is None
    assert {error["loc"] for error in data["errors"]} == {"paths./broken.post", "paths./broken.head"}
    assert all(error["msg"] for error in data["errors"])

    confirmed = client.post(f"{root}/openapi/confirm", json={"document": document})
    assert confirmed.status_code == 422, confirmed.text
    assert confirmed.json()["code"] == "VALIDATION_ERROR"
    assert confirmed.json()["details"] == data["errors"]
    assert client.get(f"{root}/endpoints").json()["data"] == before_endpoints
    assert client.get(f"{root}/cases").json()["data"] == before_cases
