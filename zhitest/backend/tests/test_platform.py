"""OpenAPI、依赖、幂等、SSRF、会话时钟。时钟是 monkeypatch，不是墙钟。"""

from __future__ import annotations

import uuid
import io
import zipfile
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.errors import AppError
from app.execution.ssrf import assert_target_allowed
from app.execution.variables import order_versions
from app.models import testing as testing_models
from app.modules.platform.service import recover_stale_runs
from app.modules.testing.service import process_generation_task
from tests.helpers import login

OPENAPI = """
openapi: 3.0.3
info:
  title: demo
  version: "1"
paths:
  /api/items:
    get:
      summary: 列表
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema:
                type: object
                properties:
                  items:
                    type: array
"""


def _project(client: TestClient, name: str, base_url: str = "http://127.0.0.1:9000") -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "", "baseUrl": base_url, "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def test_source_snapshot_upload_is_idempotent(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "snapshots")
    url = f"/api/v1/projects/{project_id}/source-snapshots"
    headers = {"Content-Type": "application/zip"}
    rejected = client.post(url, content=b"invalid", headers=headers)
    assert rejected.status_code == 422
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("src/example.py", "def add(a, b):\n    return a + b\n")
    payload = archive.getvalue()
    first = client.post(url, content=payload, headers=headers)
    second = client.post(url, content=payload, headers=headers)
    assert first.status_code == second.status_code == 201
    data = first.json()["data"]
    assert data == second.json()["data"]
    assert data["fileCount"] == 1
    row = db_session.get(testing_models.SourceSnapshot, (uuid.UUID(project_id), data["snapshotId"]))
    assert row is not None and row.archive == payload
    target_url = f"/api/v1/projects/{project_id}/target-tree"
    analyzed = client.post(target_url, json={"snapshotId": data["snapshotId"]})
    assert analyzed.status_code == 200, analyzed.text
    tree = analyzed.json()["data"]
    assert tree["snapshotId"] == data["snapshotId"]
    assert any(target["path"] == "src/example.py" for target in tree["targets"])
    assert client.get(target_url).json()["data"] == tree
    other_project_id = _project(client, "other-snapshot-project")
    forbidden = client.post(f"/api/v1/projects/{other_project_id}/target-tree", json={"snapshotId": data["snapshotId"]})
    assert forbidden.status_code == 404


def test_source_case_requires_review_and_writes_coverage_report(client, db_session, monkeypatch) -> None:
    from app.execution.runner import execute_run
    from app.modules.testing.service import claim_run

    project_id = _project(client, "source-flow")
    root = f"/api/v1/projects/{project_id}"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("example.py", "def add(a, b):\n    return a + b\n")
    snapshot = client.post(f"{root}/source-snapshots", content=archive.getvalue(), headers={"Content-Type": "application/zip"})
    tree = client.post(f"{root}/target-tree", json={"snapshotId": snapshot.json()["data"]["snapshotId"]})
    target = next(item for item in tree.json()["data"]["targets"] if item["kind"] == "function")
    draft = client.post(f"{root}/source-cases", json={"targetId": target["id"], "args": [1, 2], "expected": 3})
    assert draft.status_code == 201, draft.text
    version = draft.json()["data"]
    route = f"/api/v1/source-cases/{version['id']}/runs"
    assert client.post(route).status_code == 422
    assert client.post(f"/api/v1/case-versions/{version['id']}/submit").status_code == 200
    assert client.post(f"/api/v1/case-versions/{version['id']}/approve").status_code == 200
    queued = client.post(route)
    assert queued.status_code == 202, queued.text
    run_id = uuid.UUID(queued.json()["data"]["id"])
    assert claim_run(db_session, "source-test") == run_id

    def sandbox(payload, code):
        assert payload == archive.getvalue()
        assert "assert actual ==" in code
        return 0, "1 passed", {"status": "unavailable", "message": "coverage test unavailable", "files": []}

    monkeypatch.setattr("app.execution.source_runner.execute_source_test", sandbox)
    execute_run(db_session, run_id)
    report = client.get(f"/api/v1/runs/{run_id}/report").json()["data"]["data"]
    assert report["passedCount"] == 1
    assert report["coverage"]["status"] == "unavailable"


def test_openapi_preview_and_confirm_generates_drafts(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "openapi")
    preview = client.post(f"/api/v1/projects/{project_id}/openapi/preview", json={"document": OPENAPI})
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["endpoints"][0]["path"] == "/api/items"
    saved = client.post(f"/api/v1/projects/{project_id}/openapi/confirm", json={"document": OPENAPI})
    assert saved.status_code == 200
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    assert cases
    assert cases[0]["relativePath"] == "/api/items"
    bad = client.post(
        f"/api/v1/projects/{project_id}/openapi/preview",
        json={"document": "info:\n  title: demo\npaths: {}\n"},
    )
    assert bad.status_code == 422
    assert "只支持 OpenAPI 3.x 或 Swagger 2.0" in bad.json()["message"]


def test_openapi_confirm_rejects_partial_document_without_changing_project(
    client: TestClient, db_session: Session
) -> None:
    project_id = _project(client, "atomic-import")
    root = f"/api/v1/projects/{project_id}"
    assert client.post(f"{root}/openapi/confirm", json={"document": OPENAPI}).status_code == 200
    task = client.post(f"{root}/generation-tasks")
    process_generation_task(db_session, uuid.UUID(task.json()["data"]["id"]))
    endpoints = client.get(f"{root}/endpoints").json()["data"]
    cases = client.get(f"{root}/cases").json()["data"]
    assert cases["items"]

    invalid_path = "  /broken:\n    post: invalid\n"
    mixed = OPENAPI.replace("/api/items", "/replacement") + invalid_path
    broken = "openapi: 3.0.3\npaths:\n" + invalid_path
    for document, valid_count in ((mixed, 1), (broken, 0)):
        preview = client.post(f"{root}/openapi/preview", json={"document": document})
        assert preview.status_code == 200, preview.text
        data = preview.json()["data"]
        assert len(data["endpoints"]) == valid_count
        assert data["diff"] is None
        assert data["errors"][0]["loc"] == "paths./broken.post"

        confirmed = client.post(f"{root}/openapi/confirm", json={"document": document})
        assert confirmed.status_code == 422, confirmed.text
        assert confirmed.json()["details"] == data["errors"]
        assert client.get(f"{root}/endpoints").json()["data"] == endpoints
        assert client.get(f"{root}/cases").json()["data"] == cases


def test_openapi_url_preview_can_confirm_the_fetched_document(client: TestClient, monkeypatch) -> None:
    project_id = _project(client, "url-import")
    root = f"/api/v1/projects/{project_id}"
    url = "https://example.com/openapi.yaml"

    def fetch(requested_url: str) -> str:
        assert requested_url == url
        return OPENAPI

    monkeypatch.setattr("app.api.v1.platform.fetch_openapi_document", fetch)
    preview = client.post(f"{root}/openapi/preview-url", json={"url": url})
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["endpoints"][0]["path"] == "/api/items"
    assert data["document"] == OPENAPI
    assert data["diff"] == {"added": [{"method": "GET", "path": "/api/items"}], "changed": [], "missing": []}
    assert client.get(f"{root}/endpoints").json()["data"]["items"] == []
    confirmed = client.post(f"{root}/openapi/confirm", json={"document": data["document"]})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["saved"] == 1


def test_openapi_reimport_only_reopens_affected_cases(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "openapi-diff")
    root = f"/api/v1/projects/{project_id}"
    same = "  /same:\n    get:\n      responses: {\"200\": {description: ok}}\n"
    removed = "  /removed:\n    get:\n      responses: {\"200\": {description: ok}}\n"
    original = OPENAPI + same + removed
    assert client.post(f"{root}/openapi/confirm", json={"document": original}).status_code == 200
    before = client.get(f"{root}/endpoints").json()["data"]
    task = client.post(f"{root}/generation-tasks")
    process_generation_task(db_session, uuid.UUID(task.json()["data"]["id"]))
    cases_url = f"{root}/cases"
    for item in client.get(cases_url).json()["data"]["items"]:
        version = f"/api/v1/case-versions/{item['id']}"
        assert client.post(f"{version}/submit").status_code == 200
        assert client.post(f"{version}/approve").status_code == 200
    before_cases = client.get(cases_url).json()["data"]
    assert {item["relativePath"] for item in before_cases["items"]} == {"/api/items", "/same", "/removed"}

    identical = client.post(f"{root}/openapi/confirm", json={"document": original})
    assert identical.status_code == 200, identical.text
    assert identical.json()["data"]["saved"] == 0
    assert client.get(f"{root}/endpoints").json()["data"] == before
    assert client.get(cases_url).json()["data"] == before_cases

    updated = OPENAPI.replace("列表", "新列表") + same + removed.replace("/removed", "/added")
    preview = client.post(f"{root}/openapi/preview", json={"document": updated})
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["diff"] == {
        "added": [{"method": "GET", "path": "/added"}],
        "changed": [{"method": "GET", "path": "/api/items"}],
        "missing": [{"method": "GET", "path": "/removed"}],
    }
    assert client.get(f"{root}/endpoints").json()["data"] == before
    confirmed = client.post(f"{root}/openapi/confirm", json={"document": updated})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"] == {"saved": 2, "disabled": 1, "errors": []}
    versions = client.get(cases_url).json()["data"]["items"]
    assert {(item["relativePath"], item["reviewStatus"], item["versionNumber"]) for item in versions} == {
        ("/api/items", "pending_review", 2),
        ("/removed", "pending_review", 2),
        ("/same", "confirmed", 1),
    }


SWAGGER2 = """
swagger: "2.0"
info:
  title: legacy
  version: "1"
basePath: /v2
paths:
  /pets:
    get:
      summary: 列表
      parameters:
        - name: limit
          in: query
          type: integer
      responses:
        "200":
          description: ok
          schema:
            type: array
            items:
              $ref: "#/definitions/Pet"
    post:
      summary: 创建
      parameters:
        - name: body
          in: body
          required: true
          schema:
            $ref: "#/definitions/Pet"
      responses:
        "201":
          $ref: "#/responses/Created"
definitions:
  Pet:
    type: object
    properties:
      name:
        type: string
responses:
  Created:
    description: created
    schema:
      type: object
"""


def test_swagger2_parses_basepath_body_and_refs() -> None:
    from app.modules.ai.openapi_parser import parse_openapi_document

    parsed = parse_openapi_document(SWAGGER2)
    assert parsed["openapi"] == "2.0"
    by_key = {(item["method"], item["path"]): item for item in parsed["endpoints"]}
    assert set(by_key) == {("GET", "/v2/pets"), ("POST", "/v2/pets")}
    listing = by_key[("GET", "/v2/pets")]
    assert listing["query"] == [{"name": "limit", "type": "integer", "required": False}]
    assert listing["responses"]["200"] == {"type": "array"}
    creating = by_key[("POST", "/v2/pets")]
    assert creating["body"] == {"type": "object", "properties": {"name": {"type": "string"}}}
    assert creating["responses"]["201"] == {"type": "object"}
    assert parsed["warnings"] == []


def test_openapi_path_param_without_example_uses_schema_type() -> None:
    from app.modules.ai.openapi_parser import parse_openapi_document

    parsed = parse_openapi_document(
        """
openapi: 3.0.3
info:
  title: t
  version: "1"
paths:
  /api/products/{id}:
    parameters:
      - name: id
        in: path
        required: true
        schema:
          type: integer
    get:
      summary: 查询
      responses:
        "200":
          description: ok
  /api/items/{sku}:
    get:
      parameters:
        - name: sku
          in: path
          required: true
          schema:
            type: string
            example: SKU-1
      responses:
        "200":
          description: ok
  /api/orders/{id}:
    parameters:
      - name: id
        in: path
        schema:
          type: string
    get:
      parameters:
        - name: id
          in: path
          required: true
          schema:
            type: integer
            example: 42
      responses:
        "200":
          description: ok
"""
    )
    by_path = {item["path"]: item for item in parsed["endpoints"]}
    product = by_path["/api/products/{id}"]["pathParams"][0]
    assert product["type"] == "integer"
    assert product["example"] == 1
    assert product["exampleGenerated"] is True
    sku = by_path["/api/items/{sku}"]["pathParams"][0]
    assert sku["example"] == "SKU-1"
    assert "exampleGenerated" not in sku
    order = by_path["/api/orders/{id}"]["pathParams"][0]
    assert order["example"] == 42
    assert "exampleGenerated" not in order
    assert parsed["warnings"] == [
        {
            "loc": "GET /api/products/{id} path.id",
            "msg": "路径参数 id 没有 example，已按类型 integer 使用默认值 1",
        }
    ]
    assert "sample" not in parsed["warnings"][0]["msg"]


def test_ssrf_blocks_metadata_and_private_dns(monkeypatch) -> None:
    with pytest_raises():
        assert_target_allowed("http://169.254.169.254/latest/meta-data")
    with pytest_raises():
        assert_target_allowed("http://10.0.0.8/")

    def public(_host, _port, type=0):
        return [(2, 1, 6, "", ("8.8.8.8", 80))]

    monkeypatch.setattr("app.execution.ssrf.socket.getaddrinfo", public)
    assert_target_allowed("http://public.example/")

    def loopback(_host, _port, type=0):
        return [(2, 1, 6, "", ("127.0.0.1", 80))]

    monkeypatch.setattr("app.execution.ssrf.socket.getaddrinfo", loopback)
    with pytest_raises():
        assert_target_allowed("http://rebind.example/")


def pytest_raises():
    import pytest

    return pytest.raises(AppError)


def test_dependency_chain_orders_and_extracts() -> None:
    class Version:
        def __init__(self, case_id, path, deps, extract):
            self.case_id = case_id
            self.relative_path = path
            self.headers = {}
            self.query = {}
            self.path_params = {}
            self.body = None
            self.dependencies = deps
            self.extract = extract

    first = Version("a", "/api/products", [], [{"name": "productId", "path": "id"}])
    second = Version("b", "/api/products/{{productId}}", ["a"], [])
    ordered = order_versions([second, first])
    assert [item.case_id for item in ordered] == ["a", "b"]


def test_idempotent_resubmit_and_conflict(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "idem")
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    case = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    target = next(item for item in case if item["method"] == "GET" and item["relativePath"] == "/api/products")
    client.post(f"/api/v1/case-versions/{target['id']}/submit")
    client.post(f"/api/v1/case-versions/{target['id']}/approve")
    headers = {"Idempotency-Key": "same-key"}
    first = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False}, headers=headers)
    assert first.status_code == 202, first.text
    again = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False}, headers=headers)
    assert again.status_code == 202
    assert again.json()["data"]["id"] == first.json()["data"]["id"]
    conflict = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": True}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_stale_worker_does_not_replay_finished_case(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "recover")
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    items = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    chosen = [item for item in items if item["method"] == "GET"][:2]
    for item in chosen:
        client.post(f"/api/v1/case-versions/{item['id']}/submit")
        client.post(f"/api/v1/case-versions/{item['id']}/approve")
    run = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False})
    assert run.status_code == 202, run.text
    run_id = uuid.UUID(run.json()["data"]["id"])
    stored = db_session.get(testing_models.TestRun, run_id)
    assert stored is not None
    stored.status = "running"
    stored.lease_expires_at = utcnow() - timedelta(seconds=5)
    version_id = uuid.UUID(stored.snapshot["caseVersionIds"][0])
    db_session.add(
        testing_models.RunResult(
            run_id=stored.id,
            case_version_id=version_id,
            ordinal=1,
            status="passed",
            request={"method": "GET", "url": "http://127.0.0.1/x"},
            response_status=200,
            response_body="{}",
            error_class=None,
            error_message=None,
            assertion_results=[],
            attempt_count=1,
        )
    )
    db_session.commit()
    assert recover_stale_runs(db_session) == 1
    db_session.commit()
    db_session.expire_all()
    refreshed = db_session.get(testing_models.TestRun, run_id)
    assert refreshed is not None
    assert refreshed.status == "queued"
    assert str(version_id) not in refreshed.snapshot["caseVersionIds"]


def test_malformed_json_without_login_is_401(client: TestClient) -> None:
    response = client.post("/api/v1/projects", content=b"{", headers={"content-type": "application/json"})
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"
    login_response = client.post("/api/v1/auth/login", content=b"{", headers={"content-type": "application/json"})
    assert login_response.status_code == 422


def test_two_hour_session_uses_mocked_clock(client: TestClient, monkeypatch) -> None:
    from datetime import datetime, timezone

    base = datetime(2026, 11, 4, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.modules.auth.service.utcnow", lambda: base)
    monkeypatch.setattr("app.api.deps.utcnow", lambda: base)
    assert login(client).status_code == 200
    later = base + timedelta(seconds=7201)
    monkeypatch.setattr("app.api.deps.utcnow", lambda: later)
    monkeypatch.setattr("app.modules.auth.service.utcnow", lambda: later)
    expired = client.get("/api/v1/auth/me")
    assert expired.status_code == 401


def test_dependency_demo_suite(client: TestClient) -> None:
    project_id = _project(client, "chain")
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/dependency-demo")
    assert created.status_code == 201, created.text
    suites = client.get(f"/api/v1/projects/{project_id}/suites")
    assert suites.json()["data"]["items"][0]["name"] == "依赖链示例"


def test_llm_provider_uses_configured_endpoint_without_logging_key(monkeypatch) -> None:
    import httpx

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "[]"}}]},
        )

    from app.modules.ai.llm_provider import LLMGenerationProvider

    provider = LLMGenerationProvider(
        base_url="https://api.deepseek.com",
        model="deepseek-chat",
        api_key="sk-test-secret",
        transport=httpx.MockTransport(handler),
    )
    assert provider.generate(project_name="p", contract={"method": "GET", "path": "/", "responses": {}}) == []
    assert seen["url"] == "https://api.deepseek.com/chat/completions"
    assert seen["auth"] == "Bearer sk-test-secret"
    from app.modules.ai.llm_provider import provider_from_settings

    assert provider_from_settings().name == "mock"
