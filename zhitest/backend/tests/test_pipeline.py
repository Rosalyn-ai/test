"""Phase 2 主链路。Mock 生成不读取演示服务源码。"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from demo.sut.main import PRODUCTS, app as sut_app  # noqa: E402

from app.execution.runner import execute_run  # noqa: E402
from app.models import testing as testing_models  # noqa: E402
from app.modules.testing.service import process_generation_task  # noqa: E402
from tests.helpers import login  # noqa: E402


class FlakyProvider:
    name = "mock"

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    def generate(self, *, project_name: str, contract: dict) -> list[dict]:
        path = contract["path"]
        self.calls[path] = self.calls.get(path, 0) + 1
        if path == "/api/products" and self.calls[path] == 1:
            raise RuntimeError("第一次调用失败")
        if path == "/api/products/{id}":
            raise RuntimeError("这个接口一直失败")
        return [
            {
                "name": "可用草稿",
                "description": project_name,
                "scenario": "正常功能",
                "basis": "契约声明了 201",
                "method": "POST",
                "relativePath": path,
                "headers": {},
                "query": {},
                "pathParams": {},
                "body": {"name": "示例商品", "price": 10.5},
                "timeout": 30,
                "assertions": [{"type": "statusCode", "expected": 201}],
                "origin": "mock",
            }
        ]


def _project(client: TestClient, name: str = "商品项目", base_url: str = "http://127.0.0.1:9000") -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "phase2", "baseUrl": base_url, "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _load_and_generate(client: TestClient, project_id: str, db_session: Session) -> None:
    loaded = client.post(f"/api/v1/projects/{project_id}/contract/demo")
    assert loaded.status_code == 200, loaded.text
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    task_id = uuid.UUID(created.json()["data"]["id"])
    assert created.json()["data"]["status"] == "queued"
    process_generation_task(db_session, task_id)
    detail = client.get(f"/api/v1/generation-tasks/{task_id}")
    assert detail.json()["data"]["status"] == "succeeded"
    assert detail.json()["data"]["provider"] == "mock"


def test_generation_review_edit_and_reject(client: TestClient, db_session: Session) -> None:
    project_id = _project(client)
    _load_and_generate(client, project_id, db_session)
    cases = client.get(f"/api/v1/projects/{project_id}/cases", params={"reviewStatus": "draft"})
    items = cases.json()["data"]["items"]
    assert len(items) >= 3
    assert all(item["reviewStatus"] == "draft" for item in items)
    blocked = client.post("/api/v1/projects/" + project_id + "/runs", json={"confirmWrites": True})
    assert blocked.status_code == 422

    first = items[0]
    submitted = client.post(f"/api/v1/case-versions/{first['id']}/submit")
    assert submitted.status_code == 200
    empty_reason = client.post(f"/api/v1/case-versions/{first['id']}/reject", json={"reason": "   "})
    assert empty_reason.status_code == 422
    rejected = client.post(f"/api/v1/case-versions/{first['id']}/reject", json={"reason": "断言依据不足"})
    assert rejected.status_code == 200
    assert rejected.json()["data"]["reviewStatus"] == "rejected"
    assert rejected.json()["data"]["events"][-1]["reason"] == "断言依据不足"

    second = items[1]
    unchanged = client.post(f"/api/v1/case-versions/{second['id']}/edit", json={"name": second["name"]})
    assert unchanged.status_code == 200
    assert unchanged.json()["data"]["id"] == second["id"]
    # US-03.2：只改名称属非可执行内容，原地更新，不产生新版本、审核状态不变。
    edited = client.post(f"/api/v1/case-versions/{second['id']}/edit", json={"name": "已修改的用例"})
    assert edited.status_code == 200
    assert edited.json()["data"]["id"] == second["id"]
    assert edited.json()["data"]["versionNumber"] == second["versionNumber"]
    assert edited.json()["data"]["reviewStatus"] == "draft"
    assert edited.json()["data"]["name"] == "已修改的用例"
    version_id = edited.json()["data"]["id"]
    client.post(f"/api/v1/case-versions/{version_id}/submit")
    approved = client.post(f"/api/v1/case-versions/{version_id}/approve")
    assert approved.status_code == 200
    assert approved.json()["data"]["reviewStatus"] == "confirmed"
    new_assertions = [{"type": "statusCode", "expected": 200}]
    assert second["assertions"] != new_assertions
    revised = client.post(
        f"/api/v1/case-versions/{version_id}/edit",
        json={"assertions": new_assertions},
    )
    assert revised.status_code == 200
    assert revised.json()["data"]["reviewStatus"] == "pending_review"
    assert revised.json()["data"]["versionNumber"] == second["versionNumber"] + 1


def test_empty_assertions_cannot_be_approved(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "空断言")
    _load_and_generate(client, project_id, db_session)
    version = db_session.scalar(select(testing_models.TestCaseVersion).limit(1))
    assert version is not None
    version.assertions = []
    version.review_status = "pending_review"
    db_session.commit()
    response = client.post(f"/api/v1/case-versions/{version.id}/approve")
    assert response.status_code == 422
    assert "空断言" in response.text


def test_generation_keeps_other_targets_when_one_fails(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "部分失败")
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    task_id = uuid.UUID(created.json()["data"]["id"])
    process_generation_task(db_session, task_id, provider=FlakyProvider())
    detail = client.get(f"/api/v1/generation-tasks/{task_id}").json()["data"]
    by_status = {item["status"]: item for item in detail["targets"]}
    attempts = {item["endpointId"]: item["attempts"] for item in detail["targets"]}
    assert "failed" in by_status.values() or any(item["status"] == "failed" for item in detail["targets"])
    assert any(item["status"] == "succeeded" for item in detail["targets"])
    assert any(value == 2 for value in attempts.values())
    drafts = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    assert drafts


def test_worker_resumes_interrupted_generation_without_duplicates(client: TestClient, monkeypatch) -> None:
    from app.modules.ai.mock_provider import MockGenerationProvider
    from app.worker import tick_generation

    class WorkerInterrupted(BaseException):
        pass

    project_id = _project(client, "中断恢复")
    assert client.post(f"/api/v1/projects/{project_id}/contract/demo").status_code == 200
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202
    task_url = f"/api/v1/generation-tasks/{created.json()['data']['id']}"
    generate = MockGenerationProvider.generate
    calls = []

    def interrupted(provider, *, project_name, contract):
        assert not tick_generation()
        calls.append(contract["path"])
        if len(calls) == 2:
            raise WorkerInterrupted
        return generate(provider, project_name=project_name, contract=contract)

    with monkeypatch.context() as patch:
        patch.setattr(MockGenerationProvider, "generate", interrupted)
        with pytest.raises(WorkerInterrupted):
            tick_generation()
    paused = client.get(task_url).json()["data"]
    completed = next(target for target in paused["targets"] if target["status"] == "succeeded")
    assert paused["status"] == "running"
    assert tick_generation()
    finished = client.get(task_url).json()["data"]
    assert finished["status"] == "succeeded"
    assert finished["startedAt"] == paused["startedAt"]
    assert completed in finished["targets"]
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    assert len(cases) == len({(case["method"], case["relativePath"], case["name"]) for case in cases})


def test_write_confirmation_cancel_and_report(client: TestClient, db_session: Session) -> None:
    project_id = _project(client, "执行保护", "http://127.0.0.1:8765")
    _load_and_generate(client, project_id, db_session)
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    for item in cases:
        if item["method"] == "GET" and item["relativePath"] == "/api/products":
            client.post(f"/api/v1/case-versions/{item['id']}/submit")
            client.post(f"/api/v1/case-versions/{item['id']}/approve")
        if item["method"] == "POST":
            client.post(f"/api/v1/case-versions/{item['id']}/submit")
            approved = client.post(f"/api/v1/case-versions/{item['id']}/approve")
            assert approved.status_code == 200
    denied = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False})
    assert denied.status_code == 409
    assert denied.json()["code"] == "WRITE_CONFIRMATION_REQUIRED"
    queued = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": True})
    assert queued.status_code == 202
    run_id = queued.json()["data"]["id"]
    cancelled = client.post(f"/api/v1/runs/{run_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "cancelled"
    report = client.get(f"/api/v1/runs/{run_id}/report")
    assert report.status_code == 200
    # 柴诗雨：无真实模型密钥时，报告由内置规则研判，状态为 mock
    assert report.json()["data"]["aiStatus"] == "mock"
    again = client.post(f"/api/v1/runs/{run_id}/cancel")
    assert again.status_code == 409


@pytest.mark.parametrize("model_status", ["succeeded", "failed"])
def test_auto_report_preserves_results_and_uses_run_guidance(
    client: TestClient, db_session: Session, monkeypatch, model_status: str,
) -> None:
    from app.models.system_setting import SystemSetting
    from app.modules.ai.llm_provider import LLMGenerationProvider
    from app.modules.testing.service import process_next_report_analysis

    project_id = _project(client, "检测建议追踪")
    assert client.post(f"/api/v1/projects/{project_id}/contract/demo").status_code == 200
    guidance = "验证列表接口的状态码和返回结构"
    generation = client.post(f"/api/v1/projects/{project_id}/generation-tasks", json={"detectionGuidance": guidance})
    task_id = generation.json()["data"]["id"]

    def model_drafts(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(json.loads(request.content)["messages"][1]["content"])
        contract = prompt["contract"]
        case = {
            "name": "功能测试", "method": contract["method"], "relativePath": contract["path"],
            "pathParams": {"id": "p-1"},
            "assertions": [{"type": "statusCode", "expected": next(int(code) for code in contract["responses"] if code.startswith("2"))}],
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"cases": [case]})}}]})

    provider = LLMGenerationProvider(
        base_url="https://model.invalid", model="test-model", api_key="test-key", transport=httpx.MockTransport(model_drafts),
    )
    process_generation_task(db_session, uuid.UUID(task_id), provider=provider)
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    selected = [item["id"] for item in cases if item["method"] == "GET"]
    assert len(selected) == 2
    approved = client.post(
        f"/api/v1/projects/{project_id}/reviews/batch",
        json={"action": "submit_and_approve", "versionIds": selected},
    )
    assert approved.status_code == 200
    queued = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False})
    assert queued.status_code == 202, queued.text
    run_id = queued.json()["data"]["id"]
    run = db_session.get(testing_models.TestRun, uuid.UUID(run_id))
    run.status = "running"
    db_session.merge(SystemSetting(key="llm.apiKey", value="test-key"))
    db_session.commit()
    execute_run(db_session, run.id, transport=lambda request: (404, "{}", None, None))
    report_url = f"/api/v1/runs/{run_id}/report"
    pending = client.get(report_url).json()["data"]
    assert pending["aiStatus"] == "pending"
    assert pending["data"]["assertionFailedCount"] == 2
    frozen = pending["data"]["snapshot"]["detectionGuidance"][0]
    assert frozen["guidance"] == guidance
    assert frozen["generationTaskId"] == task_id
    assert set(frozen["caseVersionIds"]) == set(selected)

    def analyze(payload, **kwargs):
        assert payload["snapshot"]["detectionGuidance"] == [frozen]
        assert payload["assertionFailedCount"] == 2
        return model_status, "自动研判结果"

    monkeypatch.setattr("app.modules.ai.llm_provider.apply_triage", analyze)
    assert process_next_report_analysis(db_session)
    db_session.commit()
    assert not process_next_report_analysis(db_session)
    finished = client.get(report_url).json()["data"]
    assert finished["aiStatus"] == model_status
    assert finished["data"]["results"] == pending["data"]["results"]


def test_worker_executes_against_author_sut_and_keeps_report(client: TestClient, db_session: Session, monkeypatch) -> None:
    PRODUCTS.clear()
    PRODUCTS["p-1"] = {"id": "p-1", "name": "演示水杯", "price": "12.5"}
    config = uvicorn.Config(sut_app, host="127.0.0.1", port=8765, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)
    try:
        project_id = _project(client, "联调", "http://127.0.0.1:8765")
        _load_and_generate(client, project_id, db_session)
        cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
        for item in cases:
            client.post(f"/api/v1/case-versions/{item['id']}/submit")
            client.post(f"/api/v1/case-versions/{item['id']}/approve")
        created = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": True})
        assert created.status_code == 202, created.text
        run_id = uuid.UUID(created.json()["data"]["id"])
        run = db_session.get(testing_models.TestRun, run_id)
        assert run is not None
        run.status = "running"
        db_session.commit()
        execute_run(db_session, run_id)
        db_session.expire_all()
        finished = db_session.get(testing_models.TestRun, run_id)
        assert finished is not None
        assert finished.status == "succeeded"
        assert finished.assertion_failed_count > 0
        assert finished.passed_count > 0
        notifications = client.get("/api/v1/notifications").json()["data"]["items"]
        assert sum(item["title"] == "执行完成" for item in notifications) == 1
        report = db_session.scalar(select(testing_models.DataReport).where(testing_models.DataReport.run_id == run_id))
        assert report is not None
        # 柴诗雨：无真实模型密钥时，报告由内置规则研判，状态为 mock
        assert report.ai_status == "mock"
        assert "规则研判" in report.ai_message
        body = client.get(f"/api/v1/runs/{run_id}/report")
        assert body.status_code == 200
        assert body.json()["data"]["data"]["passRate"] is not None
        from app.models.system_setting import SystemSetting

        db_session.merge(SystemSetting(key="llm.apiKey", value="test-only-key"))
        db_session.merge(SystemSetting(key="llm.model", value="report-test-model"))
        db_session.commit()

        def model_analysis(payload, *, base_url, model, api_key):
            assert payload["runId"] == str(run_id)
            assert model == "report-test-model"
            assert api_key == "test-only-key"
            return "succeeded", "执行结论\n失败归因\n修复优先级\n复测方案"

        monkeypatch.setattr("app.modules.ai.llm_provider.apply_triage", model_analysis)
        analysis = client.post(f"/api/v1/runs/{run_id}/report/analysis")
        assert analysis.status_code == 200, analysis.text
        assert analysis.json()["data"]["aiStatus"] == "succeeded"
        assert analysis.json()["data"]["data"]["aiModel"] == "report-test-model"
        db_session.refresh(report)
        report.payload = {
            **report.payload,
            "coverage": {"lineCoverage": 0.7, "coveredLines": 11, "totalLines": 1573},
        }
        db_session.commit()
        exported_html = client.get(f"/api/v1/runs/{run_id}/report/export", params={"format": "html"})
        assert exported_html.status_code == 200
        assert exported_html.headers["content-disposition"].endswith('.html"')
        assert "0.7% (11/1573)" in exported_html.text
        assert "执行结论" in exported_html.text and "report-test-model" in exported_html.text
        assert "只读分享链接" not in exported_html.text
        for export_format, media_type, signature in (
            ("pdf", "application/pdf", b"%PDF-"),
            ("png", "image/png", b"\x89PNG\r\n\x1a\n"),
        ):
            exported = client.get(f"/api/v1/runs/{run_id}/report/export", params={"format": export_format})
            assert exported.status_code == 200, exported.text[:200]
            assert exported.headers["content-type"] == media_type
            assert exported.headers["content-disposition"].endswith(f'.{export_format}"')
            assert exported.content.startswith(signature)
            if export_format == "pdf":
                from app.execution.assertions import evaluate_assertions

                checks = evaluate_assertions(
                    [
                        {"type": "statusCode", "expected": 200},
                        {"type": "headerEquals", "header": "Content-Type", "expected": "application/pdf"},
                        {"type": "headerContains", "header": "Content-Disposition", "expected": ".pdf"},
                    ],
                    status_code=exported.status_code,
                    body_text="",
                    response_headers=exported.headers.multi_items(),
                )
                assert len(checks) == 3 and all(check["passed"] for check in checks)
        from datetime import datetime

        from app.modules.testing.artifacts import ArtifactStore

        evidence_url = f"/api/v1/runs/{run_id}/evidence"
        evidence = client.get(evidence_url)
        assert evidence.status_code == 200
        assert evidence.json()["results"]
        deadline = datetime.fromisoformat(evidence.json()["evidenceExpiresAt"])
        store = ArtifactStore()
        assert store.cleanup(db_session, deadline) == 1
        assert store.cleanup(db_session, deadline) == 0
        db_session.commit()
        monkeypatch.setattr("app.modules.testing.artifacts.utcnow", lambda: deadline)
        assert client.get(evidence_url).status_code == 410
        summary = client.get(f"/api/v1/runs/{run_id}/report").json()["data"]["data"]
        assert summary["passRate"] is not None
        assert all(item["request"] == {} and item["responseBody"] is None for item in summary["results"])
        remote = client.post(
            "/api/v1/projects",
            json={"name": "外网项目", "description": "", "baseUrl": "https://example.com", "envLabel": "测试"},
        )
        assert remote.status_code == 201
        client.post(f"/api/v1/projects/{remote.json()['data']['id']}/contract/demo")
        # 复用同一批已确认用例不在这个新项目里。只检查目标限制函数通过执行入口。
        from app.modules.testing.service import assert_base_url_allowed
        from app.core.errors import AppError

        with pytest.raises(AppError):
            assert_base_url_allowed("http://169.254.169.254/latest/meta-data")
    finally:
        server.should_exit = True
        thread.join(timeout=3)
