"""US-08.3 行覆盖率采集：解析、工具故障兜底、执行链路落库。

所有网络访问都用 httpx.MockTransport 模拟，不依赖真实覆盖率服务。
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.execution.coverage import collect_coverage, parse_coverage_json
from app.execution.runner import execute_run
from app.models import testing as testing_models
from app.modules.testing.service import process_generation_task
from tests.helpers import login

COVERAGE_ENDPOINT = "http://127.0.0.1:9199/coverage.json"
# 演示契约的列表断言要求 items 是数组，这里给一个最小可用响应体。
OK_BODY = json.dumps({"items": []})

COVERAGE_REPORT = {
    "files": {
        "app/util.py": {
            "executed_lines": [],
            "summary": {"covered_lines": 0, "num_statements": 0, "percent_covered": 100.0},
        },
        "app/main.py": {
            "executed_lines": [1, 2],
            "summary": {"covered_lines": 2, "num_statements": 4, "percent_covered": 50.0},
        },
    },
    "totals": {"covered_lines": 2, "num_statements": 4, "percent_covered": 50.0},
}


def _transport(payload: object) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, text=json.dumps(payload))

    return httpx.MockTransport(handle)


# ---- parse_coverage_json ----


def test_parse_coverage_json_normal() -> None:
    result = parse_coverage_json(json.dumps(COVERAGE_REPORT))
    assert result["totalLines"] == 4
    assert result["coveredLines"] == 2
    assert result["lineCoverage"] == 50.0
    # 按 path 排序
    assert [item["path"] for item in result["files"]] == ["app/main.py", "app/util.py"]
    empty = result["files"][1]
    assert empty["totalLines"] == 0
    # 没有可执行行时没有覆盖率可言，不能报 100%
    assert empty["lineCoverage"] is None


def test_parse_coverage_json_without_totals_sums_files() -> None:
    raw = {"files": COVERAGE_REPORT["files"]}
    result = parse_coverage_json(json.dumps(raw))
    assert result["totalLines"] == 4
    assert result["coveredLines"] == 2
    assert result["lineCoverage"] == 50.0


def test_parse_coverage_json_zero_statements_reports_none() -> None:
    """num_statements=0 或缺少 summary 时 lineCoverage 一律为 None，不伪造 100%。"""

    raw = {
        "files": {
            "app/empty.py": {"executed_lines": [], "summary": {"covered_lines": 0, "num_statements": 0}},
            "app/no_summary.py": {"executed_lines": []},
        },
        "totals": {"covered_lines": 0, "num_statements": 0, "percent_covered": 0.0},
    }
    result = parse_coverage_json(json.dumps(raw))
    assert result["totalLines"] == 0
    assert result["coveredLines"] == 0
    assert result["lineCoverage"] is None
    assert [item["lineCoverage"] for item in result["files"]] == [None, None]

    no_totals = parse_coverage_json(json.dumps({"files": raw["files"]}))
    assert no_totals["totalLines"] == 0
    assert no_totals["lineCoverage"] is None


def test_collect_coverage_zero_lines_is_none() -> None:
    empty_report = {"files": {}, "totals": {"covered_lines": 0, "num_statements": 0}}
    result = collect_coverage(COVERAGE_ENDPOINT, transport=_transport(empty_report))
    assert result["status"] == "collected"
    assert result["lineCoverage"] is None
    assert result["totalLines"] == 0


def test_explicit_zero_in_totals_takes_precedence_over_file_counts() -> None:
    report = {**COVERAGE_REPORT, "totals": {"covered_lines": 0, "num_statements": 4}}
    result = parse_coverage_json(json.dumps(report))
    assert result["coveredLines"] == 0
    assert result["lineCoverage"] == 0.0
    assert result["files"][0]["coveredLines"] == 2


@pytest.mark.parametrize("covered,total", [(13, 10), (-1, 10), (1, -1), (True, 10), (1.5, 10), (1, "10")])
def test_collect_rejects_invalid_line_counters(covered, total) -> None:
    counts = {"covered_lines": covered, "num_statements": total}
    for report in ({"totals": counts}, {"files": {"invalid.py": {"summary": counts}}}):
        result = collect_coverage(COVERAGE_ENDPOINT, transport=_transport(report))
        assert result["status"] == "unavailable"
        assert result["lineCoverage"] is None


def test_parse_coverage_json_rejects_invalid_structure() -> None:
    for text in ("不是 JSON", "[]", '{"foo": 1}', '{"files": []}'):
        with pytest.raises(ValueError) as exc:
            parse_coverage_json(text)
        assert "不是 coverage.py JSON 报告" in str(exc.value)


# ---- collect_coverage ----


def test_collect_coverage_unavailable_when_unconfigured() -> None:
    for value in (None, "", "   "):
        result = collect_coverage(value)
        assert result["status"] == "unavailable"
        assert result["source"] is None
        assert result["message"] == "未配置覆盖率采集地址"
        assert result["lineCoverage"] is None
        assert result["totalLines"] == 0
        assert result["files"] == []


def test_collect_coverage_handles_http_error_response() -> None:
    result = collect_coverage(
        COVERAGE_ENDPOINT, transport=_transport(httpx.Response(500, text="boom"))
    )
    assert result["status"] == "unavailable"
    assert result["message"] == "覆盖率接口返回 500"


def test_collect_coverage_handles_broken_payload() -> None:
    result = collect_coverage(
        COVERAGE_ENDPOINT, transport=_transport(httpx.Response(200, text="<html>不是 JSON</html>"))
    )
    assert result["status"] == "unavailable"
    assert result["message"].startswith("覆盖率报告无法解析")


def test_collect_coverage_swallows_connect_error() -> None:
    result = collect_coverage(
        COVERAGE_ENDPOINT, transport=_transport(httpx.ConnectError("连接被拒绝"))
    )
    assert result["status"] == "unavailable"
    assert result["message"] == "覆盖率工具不可用：ConnectError"
    assert len(result["message"]) <= 200


def test_collect_coverage_collected() -> None:
    result = collect_coverage(COVERAGE_ENDPOINT, transport=_transport(COVERAGE_REPORT))
    assert result["status"] == "collected"
    assert result["source"] == COVERAGE_ENDPOINT
    assert result["message"] == ""
    assert result["lineCoverage"] == 50.0
    assert result["totalLines"] == 4
    assert result["coveredLines"] == 2
    assert len(result["files"]) == 2
    assert result["collectedAt"]


# ---- 执行链路 ----


def _project_with_confirmed_case(client: TestClient, db_session: Session) -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": "覆盖率项目", "description": "", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    project_id = response.json()["data"]["id"]
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    db_session.commit()
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    target = next(
        item for item in cases if item["method"] == "GET" and item["relativePath"] == "/api/products"
    )
    assert client.post(f"/api/v1/case-versions/{target['id']}/submit").status_code == 200
    assert client.post(f"/api/v1/case-versions/{target['id']}/approve").status_code == 200
    return project_id


def _start_run(client: TestClient, db_session: Session, project_id: str, coverage_endpoint: str | None) -> uuid.UUID:
    body: dict[str, object] = {"confirmWrites": False}
    if coverage_endpoint is not None:
        body["coverageEndpoint"] = coverage_endpoint
    created = client.post(f"/api/v1/projects/{project_id}/runs", json=body)
    assert created.status_code == 202, created.text
    run_id = uuid.UUID(created.json()["data"]["id"])
    stored = db_session.get(testing_models.TestRun, run_id)
    assert stored is not None
    assert stored.snapshot["coverageEndpoint"] == coverage_endpoint
    stored.status = "running"
    db_session.commit()
    return run_id


def test_execute_run_persists_collected_coverage(client: TestClient, db_session: Session) -> None:
    project_id = _project_with_confirmed_case(client, db_session)
    run_id = _start_run(client, db_session, project_id, COVERAGE_ENDPOINT)
    execute_run(
        db_session,
        run_id,
        transport=lambda request: (200, OK_BODY, None, None),
        coverage_transport=_transport(COVERAGE_REPORT),
    )
    db_session.expire_all()
    finished = db_session.get(testing_models.TestRun, run_id)
    assert finished is not None
    assert finished.status == "succeeded"
    assert finished.coverage is not None
    assert finished.coverage["status"] == "collected"
    assert finished.coverage["lineCoverage"] == 50.0
    assert finished.passed_count == 1

    report = db_session.scalar(
        select(testing_models.DataReport).where(testing_models.DataReport.run_id == run_id)
    )
    assert report is not None
    assert report.payload["coverage"]["status"] == "collected"

    detail = client.get(f"/api/v1/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["coverage"]["lineCoverage"] == 50.0
    coverage = client.get(f"/api/v1/runs/{run_id}/coverage")
    assert coverage.status_code == 200, coverage.text
    assert coverage.json()["data"]["runId"] == str(run_id)
    assert coverage.json()["data"]["coverage"]["status"] == "collected"


def test_coverage_tool_failure_keeps_run_results(client: TestClient, db_session: Session) -> None:
    project_id = _project_with_confirmed_case(client, db_session)
    run_id = _start_run(client, db_session, project_id, COVERAGE_ENDPOINT)
    execute_run(
        db_session,
        run_id,
        transport=lambda request: (200, OK_BODY, None, None),
        coverage_transport=_transport(httpx.ConnectError("覆盖率服务挂了")),
    )
    db_session.expire_all()
    finished = db_session.get(testing_models.TestRun, run_id)
    assert finished is not None
    # 覆盖率故障绝不影响执行结果
    assert finished.status == "succeeded"
    assert finished.passed_count == 1
    assert finished.executed_count == 1
    assert finished.coverage is not None
    assert finished.coverage["status"] == "unavailable"
    report = db_session.scalar(
        select(testing_models.DataReport).where(testing_models.DataReport.run_id == run_id)
    )
    assert report is not None
    assert len(report.payload["results"]) == 1
    detail = client.get(f"/api/v1/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["results"][0]["status"] == "passed"
    coverage = client.get(f"/api/v1/runs/{run_id}/coverage")
    assert coverage.status_code == 200
    assert coverage.json()["data"]["coverage"]["status"] == "unavailable"
    assert coverage.json()["data"]["coverage"]["message"] == "覆盖率工具不可用：ConnectError"


def test_coverage_endpoint_defaults_to_unavailable(client: TestClient, db_session: Session) -> None:
    project_id = _project_with_confirmed_case(client, db_session)
    run_id = _start_run(client, db_session, project_id, None)
    execute_run(db_session, run_id, transport=lambda request: (200, OK_BODY, None, None))
    db_session.expire_all()
    finished = db_session.get(testing_models.TestRun, run_id)
    assert finished is not None
    assert finished.coverage is not None
    assert finished.coverage["status"] == "unavailable"
    assert finished.coverage["message"] == "未配置覆盖率采集地址"
