from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urljoin

from app.core.clock import utcnow
from app.core.errors import AppError
from app.execution.variables import extract_values, substitute

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.execution.assertions import evaluate_assertions
from app.execution.coverage import collect_coverage
from app.execution.redaction import redact_record
from app.execution.ssrf import send_checked
from app.models.project import Project
from app.models.testing import RunResult, TestCaseVersion, TestRun
from app.modules.artifacts.service import archive_run_safely
from app.modules.testing.service import _write_report, assert_base_url_allowed

logger = logging.getLogger("zhitest.runner")

BasicResponse = tuple[int | None, str, str | None, str | None]
HeaderResponse = tuple[int | None, str, str | None, str | None, list[tuple[str, str]]]
Transport = Callable[[dict[str, Any]], BasicResponse | HeaderResponse]
READ_METHODS = {"GET", "HEAD"}


def execute_run(
    db: Session,
    run_id: uuid.UUID,
    transport: Transport | None = None,
    coverage_transport: httpx.BaseTransport | None = None,
) -> None:
    run = db.get(TestRun, run_id)
    if run is None or run.status not in {"running", "cancelling"}:
        return
    if run.snapshot.get("mode") == "pytest":
        _execute_source_run(db, run)
        return
    project = db.get(Project, run.project_id)
    if project is None:
        _finish(db, run, "failed", "项目不存在", coverage_transport)
        return
    base_url = run.snapshot.get("baseUrl") or project.base_url
    try:
        assert_base_url_allowed(base_url)
    except Exception as exc:
        _finish(db, run, "aborted", str(exc), coverage_transport)
        return
    version_ids = [uuid.UUID(item) for item in run.snapshot.get("caseVersionIds", [])]
    versions = []
    for vid in version_ids:
        version = db.get(TestCaseVersion, vid)
        if version is not None:
            versions.append(version)
    sender = transport or _http_transport
    consecutive_connect_failures = 0
    aborted = False
    failed_cases: set[str] = set()
    variables: dict[str, Any] = {}
    buffered: dict[int, dict[str, Any]] = {}
    for index, version in enumerate(versions, start=1):
        db.refresh(run)
        now = utcnow()
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=60)
        # A dispatched batch may already have responses. Persist them before cancelling.
        if index not in buffered and (run.cancel_requested or run.status == "cancelling"):
            _skip_rest(db, run, versions[index - 1 :], index, "用户取消")
            _finish(db, run, "cancelled", "用户取消", coverage_transport)
            return
        if index not in buffered and aborted:
            _skip_rest(db, run, versions[index - 1 :], index, "环境异常")
            _finish(db, run, "aborted", "连续连接失败，已中止", coverage_transport)
            return
        if any(str(dep) in failed_cases for dep in (version.dependencies or [])):
            _skip_one(db, run, version, index, "前置用例失败")
            failed_cases.add(str(version.case_id))
            db.commit()
            continue
        try:
            rendered = _render_version(version, variables)
        except AppError as exc:
            outcome = _error_outcome(
                {"method": version.method, "url": version.relative_path},
                "variable_missing",
                exc.message,
                1,
            )
            _save_result(db, run, version, index, outcome)
            failed_cases.add(str(version.case_id))
            db.commit()
            continue
        if index not in buffered:
            buffered.update(_execute_read_batch(base_url, versions, index, variables, sender))
        outcome = buffered.pop(index) if index in buffered else _execute_with_retry(base_url, rendered, sender)
        _save_result(db, run, version, index, outcome)
        if outcome["error_class"] in {"connect_error", "timeout"}:
            consecutive_connect_failures += 1
            if consecutive_connect_failures >= 5:
                aborted = True
        else:
            consecutive_connect_failures = 0
        if outcome["status"] == "passed":
            variables.update(extract_values(version.extract or [], outcome.get("response_body") or ""))
        else:
            failed_cases.add(str(version.case_id))
        db.commit()
    db.refresh(run)
    if aborted:
        _finish(db, run, "aborted", "连续连接失败，已中止", coverage_transport)
        return
    if run.cancel_requested or run.status == "cancelling":
        _finish(db, run, "cancelled", "用户取消", coverage_transport)
        return
    _finish(db, run, "succeeded", None, coverage_transport)


def _execute_with_retry(base_url: str, rendered: Any, sender: Transport) -> dict[str, Any]:
    outcome = _execute_case(base_url, rendered, sender)
    if outcome["error_class"] in {"connect_error", "timeout"} and rendered.method in READ_METHODS:
        outcome = _execute_case(base_url, rendered, sender)
        outcome["attempt_count"] = 2
    return outcome


def _execute_source_run(db: Session, run: TestRun) -> None:
    from app.execution.source_runner import execute_source_test
    from app.models.testing import SourceSnapshot

    version = db.get(TestCaseVersion, uuid.UUID(run.snapshot["caseVersionIds"][0]))
    if version is None or not version.pytest_code:
        _finish(db, run, "failed", "找不到已审核的 pytest 版本")
        return
    if run.cancel_requested or run.status == "cancelling":
        _skip_rest(db, run, [version], 1, "用户取消")
        _finish(db, run, "cancelled", "用户取消")
        return
    snapshot = db.get(SourceSnapshot, (run.project_id, run.snapshot["snapshotId"]))
    if snapshot is None:
        _finish(db, run, "failed", "源码快照不存在")
        return
    request = {"method": "PYTEST", "url": version.relative_path, "snapshotId": snapshot.digest}
    code, output, run.coverage = execute_source_test(snapshot.archive, version.pytest_code)
    if code in {0, 1}:
        outcome = {
            **_error_outcome(request, "pytest_failed" if code else None, "pytest 断言失败" if code else None, 1, body=output),
            "status": "assertion_failed" if code else "passed",
        }
    else:
        outcome = _error_outcome(request, "pytest_execution_error", output[:200], 1, body=output)
    _save_result(db, run, version, 1, outcome)
    db.commit()
    _finish(db, run, "succeeded" if code in {0, 1} else "failed", None if code in {0, 1} else output[:200])


def _execute_read_batch(
    base_url: str,
    versions: list[TestCaseVersion],
    index: int,
    variables: dict[str, Any],
    sender: Transport,
) -> dict[int, dict[str, Any]]:
    requests = []
    for version in versions[index - 1 : index + 4]:
        if version.method not in READ_METHODS or version.dependencies or version.extract:
            break
        try:
            requests.append(_render_version(version, variables))
        except AppError:
            break
    if len(requests) < 2:
        return {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(_execute_with_retry, base_url, request, sender) for request in requests]
        return {ordinal: future.result() for ordinal, future in enumerate(futures, start=index)}


def _render_version(version: TestCaseVersion, variables: dict[str, Any]) -> Any:
    return type(
        "RenderedCase",
        (),
        {
            "method": version.method,
            "relative_path": substitute(version.relative_path, variables),
            "headers": substitute(version.headers or {}, variables),
            "query": substitute(version.query or {}, variables),
            "path_params": substitute(version.path_params or {}, variables),
            "body": substitute(version.body, variables),
            "timeout_seconds": version.timeout_seconds,
            "assertions": version.assertions,
        },
    )()


def _skip_one(db: Session, run: TestRun, version: TestCaseVersion, ordinal: int, reason: str) -> None:
    db.add(
        RunResult(
            run_id=run.id,
            case_version_id=version.id,
            ordinal=ordinal,
            status="skipped",
            request={"method": version.method, "url": version.relative_path},
            response_status=None,
            response_body=None,
            error_class="skipped",
            error_message=reason,
            assertion_results=[],
            attempt_count=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    run.skipped_count += 1


def _execute_case(base_url: str, version: TestCaseVersion, transport: Transport) -> dict[str, Any]:
    url = _build_url(base_url, version.relative_path, version.path_params or {})
    request = {
        "method": version.method,
        "url": url,
        "query": version.query or {},
        "headers": version.headers or {},
        "body": version.body,
        "timeout": version.timeout_seconds,
    }
    try:
        assert_base_url_allowed(url)
    except Exception as exc:
        return _error_outcome(request, "target_rejected", str(exc), 1)
    result = transport(request)
    status, body, error_class, error_message = result[:4]
    if error_class:
        return _error_outcome(request, error_class, error_message or error_class, 1, status, body)
    assertions = evaluate_assertions(
        list(version.assertions or []), status_code=status, body_text=body,
        response_headers=result[4] if len(result) == 5 else None,
    )
    passed = all(item["passed"] for item in assertions) if assertions else False
    return {
        "status": "passed" if passed else "assertion_failed",
        "request": request,
        "response_status": status,
        "response_body": body[:20000],
        "error_class": None if passed else "assertion_failed",
        "error_message": None if passed else "存在未通过的断言",
        "assertion_results": assertions,
        "attempt_count": 1,
    }


def _error_outcome(
    request: dict[str, Any],
    error_class: str,
    message: str,
    attempts: int,
    status: int | None = None,
    body: str = "",
) -> dict[str, Any]:
    return {
        "status": "execution_error",
        "request": request,
        "response_status": status,
        "response_body": (body or "")[:20000],
        "error_class": error_class,
        "error_message": message,
        "assertion_results": [],
        "attempt_count": attempts,
    }


def _save_result(db: Session, run: TestRun, version: TestCaseVersion, ordinal: int, outcome: dict[str, Any]) -> None:
    evidence = redact_record(outcome, version.assertions)
    db.add(
        RunResult(
            run_id=run.id,
            case_version_id=version.id,
            ordinal=ordinal,
            status=outcome["status"],
            request=evidence["request"],
            response_status=outcome["response_status"],
            response_body=evidence["response_body"],
            error_class=outcome["error_class"],
            error_message=evidence["error_message"],
            assertion_results=evidence["assertion_results"],
            attempt_count=outcome["attempt_count"],
            created_at=datetime.now(timezone.utc),
        )
    )
    run.executed_count += 1
    if outcome["status"] == "passed":
        run.passed_count += 1
    elif outcome["status"] == "assertion_failed":
        run.assertion_failed_count += 1
    else:
        run.execution_error_count += 1


def _skip_rest(db: Session, run: TestRun, versions: list[TestCaseVersion], start_ordinal: int, reason: str) -> None:
    for offset, version in enumerate(versions):
        db.add(
            RunResult(
                run_id=run.id,
                case_version_id=version.id,
                ordinal=start_ordinal + offset,
                status="skipped",
                request={"method": version.method, "url": version.relative_path},
                response_status=None,
                response_body=None,
                error_class="skipped",
                error_message=reason,
                assertion_results=[],
                attempt_count=0,
                created_at=datetime.now(timezone.utc),
            )
        )
        run.skipped_count += 1


def _finish(
    db: Session,
    run: TestRun,
    status: str,
    reason: str | None,
    coverage_transport: httpx.BaseTransport | None = None,
) -> None:
    db.flush()
    db.refresh(run, with_for_update=True)
    if run.status not in {"running", "cancelling"}:
        db.rollback()
        return
    if run.status == "cancelling" or run.cancel_requested:
        status, reason = "cancelled", "用户取消"
    run.status = status
    run.abort_reason = reason
    run.finished_at = datetime.now(timezone.utc)
    # US-08.3：覆盖率采集放在写报告之前，结果随报告一起持久化。
    # 覆盖工具故障绝不影响 run.status / 计数 / 结果，因此这里再兜一层异常处理。
    try:
        if run.snapshot.get("mode") != "pytest":
            run.coverage = collect_coverage(
                run.snapshot.get("coverageEndpoint"), transport=coverage_transport
            )
    except Exception as exc:  # noqa: BLE001 - 覆盖率不得影响执行结果
        logger.warning("覆盖率采集失败 run=%s: %s", run.id, exc)
        run.coverage = {
            "status": "unavailable",
            "source": None,
            "message": f"覆盖率工具不可用：{type(exc).__name__}",
            "lineCoverage": None,
            "totalLines": 0,
            "coveredLines": 0,
            "files": [],
        }
    _write_report(db, run)
    db.commit()
    # US-08.4：结果已提交，再单独归档证据。归档失败不回滚执行结果。
    try:
        archive_run_safely(db, run)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 归档提交失败同样不影响已提交的结果
        logger.warning("证据归档提交失败 run=%s: %s", run.id, exc)
        db.rollback()


def _build_url(base_url: str, path: str, path_params: dict[str, Any]) -> str:
    rendered = path
    for key, value in path_params.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return urljoin(base_url.rstrip("/") + "/", rendered.lstrip("/"))


def _http_transport(request: dict[str, Any]) -> BasicResponse | HeaderResponse:
    timeout = float(request.get("timeout") or 30)
    try:
        # trust_env=False：测试流量必须直连被测目标，不能走宿主机的系统代理
        # （Windows 上 httpx 会读取 IE/系统代理设置，会把回环地址转发给代理导致 502）。
        with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            response = send_checked(
                client,
                request["method"],
                request["url"],
                params=request.get("query") or None,
                headers=request.get("headers") or None,
                json=request.get("body") if request.get("body") is not None else None,
            )
            if request["method"] in READ_METHODS and response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if location:
                    target = urljoin(str(response.url), location)
                    try:
                        response = send_checked(client, request["method"], target)
                    except AppError as exc:
                        return None, "", "ssrf_redirect", exc.message
    except AppError as exc:
        return None, "", "target_rejected", exc.message
    except httpx.TimeoutException:
        return None, "", "timeout", "请求超时"
    except httpx.TransportError as exc:
        return None, "", "connect_error", str(exc)
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    body = "" if media_type in {"application/pdf", "application/octet-stream"} or media_type.startswith("image/") else response.text
    return response.status_code, body, None, None, response.headers.multi_items()


def counts_from_results(db: Session, run: TestRun) -> None:
    results = list(db.scalars(select(RunResult).where(RunResult.run_id == run.id)).all())
    run.executed_count = sum(1 for item in results if item.status != "skipped")
    run.passed_count = sum(1 for item in results if item.status == "passed")
    run.assertion_failed_count = sum(1 for item in results if item.status == "assertion_failed")
    run.execution_error_count = sum(1 for item in results if item.status == "execution_error")
    run.skipped_count = sum(1 for item in results if item.status == "skipped")
