from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.execution.assertions import HEADER_ASSERTIONS, validate_header_assertion
from app.models.project import Project
from app.modules.ai.mock_provider import GENERATION_CASE_GOAL, QUERY_COVERAGE_SCENARIO, MockGenerationProvider
from app.models.testing import (
    ApiEndpoint,
    DataReport,
    GenerationTarget,
    GenerationTask,
    ReviewEvent,
    RunResult,
    TestCase,
    TestCaseVersion,
    TestRun,
)
from app.models.user import User
from app.modules.ai.demo_contract import DEMO_CONTRACT
from app.modules.audit.service import write_audit
from app.modules.projects.service import get_owned_project, get_writable_project
from app.modules.system_settings.limits import (
    GenerationCallMeter,
    ModelLimitExceeded,
    classify_model_failure,
    elapsed_ms,
    generation_operation_key,
    preflight_limits,
)

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ACTIVE_RUN = {"queued", "running", "cancelling"}
AI_MESSAGE = "未配置真实研判模型。这里只展示数据报告，不把 Mock 生成说成模型分析。"

# US-03.2：可执行内容——决定请求如何发送、结果如何判定，任一字段变化才新增版本并重新走审核。
# pytest_code / declared_variables 属 US-07.2 的 pytest 草稿，同样影响"能不能跑、跑出什么"，
# 因此一并计入可执行内容；只改名称/描述不会因为草稿未变而误判为变更。
EXECUTABLE_FIELDS: tuple[str, ...] = (
    "method",
    "relative_path",
    "headers",
    "query",
    "path_params",
    "body",
    "timeout_seconds",
    "assertions",
    "extract",
    "dependencies",
    "pytest_code",
    "declared_variables",
)
# 非可执行内容：仅用于展示与说明，原地更新当前版本，不改变版本号与审核状态。
META_FIELDS: tuple[str, ...] = ("name", "description", "scenario", "basis")


def pass_rate(passed: int, assertion_failed: int) -> tuple[float | None, str]:
    denominator = passed + assertion_failed
    if denominator == 0:
        return None, "无可判定结果"
    rate = passed / denominator
    return rate, f"{round(rate * 100)}%"


def load_demo_contract(db: Session, user: User, project_id: uuid.UUID, ip: str | None) -> list[ApiEndpoint]:
    project = get_writable_project(db, user, project_id)
    created: list[ApiEndpoint] = []
    for item in DEMO_CONTRACT:
        method = str(item["method"])
        path = str(item["path"])
        existing = db.scalar(
            select(ApiEndpoint).where(
                ApiEndpoint.project_id == project.id,
                ApiEndpoint.method == method,
                ApiEndpoint.path == path,
            )
        )
        if existing is not None:
            created.append(existing)
            continue
        endpoint = ApiEndpoint(
            project_id=project.id,
            spec_version=1,
            method=method,
            path=path,
            summary=str(item.get("summary") or ""),
            contract=item,
            created_at=datetime.now(timezone.utc),
        )
        db.add(endpoint)
        db.flush()
        created.append(endpoint)
    write_audit(
        db,
        action="contract.demo_load",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={"count": len(created), "source": "author-demo-contract"},
        ip=ip,
    )
    return created


def endpoint_payload(endpoint: ApiEndpoint) -> dict[str, object]:
    return {
        "id": str(endpoint.id),
        "projectId": str(endpoint.project_id),
        "specVersion": endpoint.spec_version,
        "disabled": endpoint.disabled,
        "method": endpoint.method,
        "path": endpoint.path,
        "summary": endpoint.summary,
        "createdAt": endpoint.created_at.isoformat(),
    }


def list_endpoints(db: Session, user: User, project_id: uuid.UUID) -> list[ApiEndpoint]:
    get_owned_project(db, user, project_id)
    return list(
        db.scalars(
            select(ApiEndpoint).where(ApiEndpoint.project_id == project_id).order_by(ApiEndpoint.created_at)
        ).all()
    )


def create_generation_task(
    db: Session, user: User, project_id: uuid.UUID, ip: str | None, *, detection_guidance: str | None = None
) -> GenerationTask:
    project = get_writable_project(db, user, project_id)
    # FR-TASK-01 / US-10.2：提交前统一校验预算和资源，用尽时返回独立失败原因。
    preflight_limits(db)
    endpoints = list(
        db.scalars(
            select(ApiEndpoint).where(ApiEndpoint.project_id == project.id, ApiEndpoint.disabled.is_(False))
        ).all()
    )
    if not endpoints:
        raise AppError(422, "VALIDATION_ERROR", "项目还没有接口契约，无法生成用例")
    from app.modules.ai.llm_provider import provider_from_settings, redact_secrets

    provider = provider_from_settings(db)
    provider_name, model_name = provider.name, getattr(provider, "model", None)
    guidance = redact_secrets(detection_guidance or "").strip() or None
    task = GenerationTask(
        project_id=project.id,
        status="queued",
        provider=provider_name,
        model_name=model_name,
        detection_guidance=guidance,
        created_by=user.id,
        created_at=datetime.now(timezone.utc),
    )
    db.add(task)
    db.flush()
    for endpoint in endpoints:
        db.add(GenerationTarget(task_id=task.id, endpoint_id=endpoint.id, status="queued", attempts=0))
    write_audit(
        db,
        action="generation.create",
        actor_id=user.id,
        resource_type="generation_task",
        resource_id=str(task.id),
        detail={"endpointCount": len(endpoints), "provider": provider_name, "model": model_name},
        ip=ip,
    )
    db.flush()  # autoflush=False，创建响应必须已能读到全部目标。
    return task


def generation_payload(db: Session, task: GenerationTask) -> dict[str, object]:
    targets = list(db.scalars(select(GenerationTarget).where(GenerationTarget.task_id == task.id)).all())
    counts = dict(db.execute(
        select(TestCase.endpoint_id, func.count()).where(TestCase.generation_task_id == task.id).group_by(TestCase.endpoint_id)
    ).all())
    return {
        "id": str(task.id),
        "projectId": str(task.project_id),
        "status": task.status,
        "provider": task.provider,
        "model": task.model_name,
        "hasDetectionGuidance": bool(task.detection_guidance),
        "targetCount": len(targets),
        "draftCount": sum(counts.values()),
        "caseGoalPerEndpoint": GENERATION_CASE_GOAL,
        "underGoalCount": sum(
            item.status == "succeeded" and counts.get(item.endpoint_id, 0) < GENERATION_CASE_GOAL for item in targets
        ),
        "succeededCount": sum(1 for item in targets if item.status == "succeeded"),
        "failedCount": sum(1 for item in targets if item.status == "failed"),
        "error": task.error,
        "createdAt": task.created_at.isoformat(),
        "startedAt": task.started_at.isoformat() if task.started_at else None,
        "finishedAt": task.finished_at.isoformat() if task.finished_at else None,
        "targets": [
            {
                "id": str(item.id),
                "endpointId": str(item.endpoint_id),
                "status": item.status,
                "attempts": item.attempts,
                "draftCount": counts.get(item.endpoint_id, 0),
                "error": item.error,
            }
            for item in targets
        ],
    }


def get_generation_task(db: Session, user: User, task_id: uuid.UUID) -> GenerationTask:
    task = db.get(GenerationTask, task_id)
    if task is None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    get_owned_project(db, user, task.project_id)
    return task


def latest_versions(db: Session, project_id: uuid.UUID) -> list[TestCaseVersion]:
    cases = list(db.scalars(select(TestCase).where(TestCase.project_id == project_id)).all())
    versions: list[TestCaseVersion] = []
    for case in cases:
        version = db.scalar(
            select(TestCaseVersion)
            .where(TestCaseVersion.case_id == case.id)
            .order_by(TestCaseVersion.version_number.desc())
            .limit(1)
        )
        if version is not None:
            versions.append(version)
    return versions


def version_payload(db: Session, version: TestCaseVersion) -> dict[str, object]:
    db.flush()
    case = db.get(TestCase, version.case_id)
    events = list(
        db.scalars(
            select(ReviewEvent).where(ReviewEvent.version_id == version.id).order_by(ReviewEvent.created_at)
        ).all()
    )
    history = list(
        db.scalars(
            select(TestCaseVersion)
            .where(TestCaseVersion.case_id == version.case_id)
            .order_by(TestCaseVersion.version_number)
        ).all()
    )
    return {
        "id": str(version.id),
        "caseId": str(version.case_id),
        "projectId": str(case.project_id) if case else None,
        "endpointId": str(case.endpoint_id) if case else None,
        "versionNumber": version.version_number,
        "specVersion": version.spec_version,
        "name": version.name,
        "description": version.description,
        "scenario": version.scenario,
        "basis": version.basis,
        "method": version.method,
        "relativePath": version.relative_path,
        "headers": version.headers,
        "query": version.query,
        "pathParams": version.path_params,
        "body": version.body,
        "timeout": version.timeout_seconds,
        "assertions": version.assertions,
        "dependencies": list(version.dependencies or []),
        # US-07.2：pytest 草稿随版本返回，前端/审核页可据此展示门禁依据；
        # 为 null 表示该用例还没有 pytest 草稿（存量 HTTP 用例）。
        "pytestCode": version.pytest_code,
        "declaredVariables": list(version.declared_variables or []),
        "reviewStatus": version.review_status,
        "enabled": version.enabled,
        "origin": version.origin,
        "createdAt": version.created_at.isoformat(),
        "events": [
            {
                "id": str(event.id),
                "action": event.action,
                "reason": event.reason,
                "actorId": str(event.actor_id) if event.actor_id else None,
                "createdAt": event.created_at.isoformat(),
            }
            for event in events
        ],
        "history": [
            {
                "id": str(item.id),
                "versionNumber": item.version_number,
                "reviewStatus": item.review_status,
                "name": item.name,
                "createdAt": item.created_at.isoformat(),
            }
            for item in history
        ],
    }


def list_cases(db: Session, user: User, project_id: uuid.UUID, review_status: str | None) -> list[dict[str, object]]:
    get_owned_project(db, user, project_id)
    rows = []
    for version in latest_versions(db, project_id):
        if review_status and version.review_status != review_status:
            continue
        rows.append(version_payload(db, version))
    return rows


def get_version_for_user(
    db: Session, user: User, version_id: uuid.UUID, *, for_update: bool = False
) -> TestCaseVersion:
    version = db.get(TestCaseVersion, version_id)
    if version is None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    case = db.get(TestCase, version.case_id)
    if case is None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    if for_update:
        get_writable_project(db, user, case.project_id)
    else:
        get_owned_project(db, user, case.project_id)
    return version


def _require_latest(db: Session, version: TestCaseVersion) -> None:
    latest = db.scalar(
        select(func.max(TestCaseVersion.version_number)).where(TestCaseVersion.case_id == version.case_id)
    )
    if latest != version.version_number:
        raise AppError(409, "CONFLICT", "只能操作该用例的最新版本")


def evaluate_pytest_baseline(
    db: Session,
    user: User,
    code: str,
    ip: str | None,
    *,
    declared_variables: list[str] | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    """US-07.2 审核流复用：在草稿进入审核前做基线校验门禁并留痕。

    返回 ``baseline_gate`` 的决策；无论放行或拦截都写审计日志，便于追溯
    "有问题的用例为何被拦"。本函数不改用例状态、不碰数据库表结构，
    因此可安全地与现有 submit_review / approve_version 串联：
    调用方在 gate 返回 allowed=True 后才继续提交审核。

    ``stage`` 记录门禁发生的环节（独立端点 / submit / approve），便于区分
    "结果上报"与"强制拦截"两类留痕。
    """
    from app.modules.testing.pytest_validator import baseline_gate, validate_pytest_draft

    report = validate_pytest_draft(code, declared_variables=declared_variables or [])
    decision = baseline_gate(report)
    detail: dict[str, Any] = {"decision": decision["decision"], "codes": decision["codes"]}
    if stage:
        detail["stage"] = stage
    write_audit(
        db,
        action="pytest.baseline_check",
        actor_id=user.id,
        resource_type="pytest_draft",
        detail=detail,
        ip=ip,
    )
    return decision


def generate_pytest_draft_for_version(
    db: Session,
    user: User,
    version_id: uuid.UUID,
    ip: str | None,
) -> TestCaseVersion:
    """US-07.1 补位：为接口用例生成 pytest 草稿并落库，随后走同一条审核门禁。

    仅草稿/已驳回版本可生成；已确认用例需先编辑产生新版本再生成。
    生成的草稿与模板变量写入 ``pytest_code`` / ``declared_variables``，
    之后 submit / approve 即使不传参也会被门禁复检（见 ``_resolve_pytest_draft``）。
    """
    from app.modules.testing.pytest_generator import generate_pytest_draft

    version = get_version_for_user(db, user, version_id)
    _require_latest(db, version)
    if version.method == "PYTEST":
        raise AppError(409, "CONFLICT", "该用例已是 pytest 用例，无需生成草稿")
    if version.review_status not in {"draft", "rejected"}:
        raise AppError(409, "CONFLICT", "只有草稿或已驳回的用例可以生成 pytest 草稿")
    code, declared = generate_pytest_draft(version)
    version.pytest_code = code
    version.declared_variables = declared
    db.flush()
    write_audit(
        db,
        action="pytest.draft_generated",
        actor_id=user.id,
        resource_type="pytest_draft",
        detail={
            "versionId": str(version.id),
            "method": version.method,
            "path": version.relative_path,
            "declaredVariables": declared,
        },
        ip=ip,
    )
    return version


def _enforce_pytest_baseline(
    db: Session,
    user: User,
    code: str,
    ip: str | None,
    *,
    declared_variables: list[str] | None = None,
    stage: str,
) -> None:
    """US-07.2 审核流强制关卡：草稿未过基线校验时阻断提交/通过，并保留拦截留痕。

    ``get_db`` 在异常路径会 rollback，若此处直接抛 AppError，刚写入的
    ``pytest.baseline_check`` 审计会一并回滚，"有问题的用例为何被拦"就无从追溯。
    因此拦截前先提交一次；此时尚未修改用例状态，提交内容只有审计与安全相关的
    会话续期，不会把半个审核动作写进库。
    """
    decision = evaluate_pytest_baseline(
        db,
        user,
        code,
        ip,
        declared_variables=declared_variables or [],
        stage=stage,
    )
    if decision["allowed"]:
        return
    if not db.in_nested_transaction():
        db.commit()
    raise AppError(
        422,
        "VALIDATION_ERROR",
        "pytest 基线校验未通过，禁止提交审核或通过审核",
        {
            "decision": decision["decision"],
            "codes": decision["codes"],
            "issues": decision["report"]["issues"],
            "stage": stage,
        },
    )


def _resolve_pytest_draft(
    version: TestCaseVersion,
    pytest_code: str | None,
    declared_variables: list[str] | None,
) -> tuple[str | None, list[str]]:
    """确定本次审核动作要校验的 pytest 草稿。

    优先级：请求体显式传入 > 版本上已持久化的草稿。请求体优先是为了支持
    审核人修改后立即复核（不必先落库再校验）；两者都没有时返回 None，
    表示该用例尚无 pytest 草稿，保持原有 HTTP 用例的审核行为不变。
    """
    if pytest_code is not None:
        return pytest_code, list(declared_variables or [])
    if version.pytest_code:
        return version.pytest_code, list(version.declared_variables or [])
    return None, []


def _apply_pytest_draft(
    version: TestCaseVersion,
    code: str | None,
    declared_variables: list[str],
) -> None:
    """门禁放行后把草稿写回版本，保证后续 approve 即使不再传参也必然复检。"""
    if code is None:
        return
    version.pytest_code = code
    version.declared_variables = list(declared_variables)


def submit_review(
    db: Session,
    user: User,
    version_id: uuid.UUID,
    ip: str | None,
    *,
    pytest_code: str | None = None,
    declared_variables: list[str] | None = None,
) -> TestCaseVersion:
    version = get_version_for_user(db, user, version_id, for_update=True)
    _require_latest(db, version)
    if version.review_status not in {"draft", "rejected"}:
        raise AppError(409, "CONFLICT", "当前状态不能提交审核")
    if not version.assertions:
        raise AppError(422, "VALIDATION_ERROR", "空断言用例不能提交审核")
    code, variables = _resolve_pytest_draft(version, pytest_code, declared_variables)
    if code is not None:
        _enforce_pytest_baseline(db, user, code, ip, declared_variables=variables, stage="submit")
        _apply_pytest_draft(version, code, variables)
    version.review_status = "pending_review"
    db.add(ReviewEvent(version_id=version.id, action="submit", actor_id=user.id, created_at=datetime.now(timezone.utc)))
    write_audit(db, action="case.submit", actor_id=user.id, resource_type="case_version", resource_id=str(version.id), ip=ip)
    return version


def approve_version(
    db: Session,
    user: User,
    version_id: uuid.UUID,
    ip: str | None,
    *,
    pytest_code: str | None = None,
    declared_variables: list[str] | None = None,
) -> TestCaseVersion:
    version = get_version_for_user(db, user, version_id, for_update=True)
    _require_latest(db, version)
    if version.review_status != "pending_review":
        raise AppError(409, "CONFLICT", "只有待审核用例可以通过")
    if not version.assertions:
        raise AppError(422, "VALIDATION_ERROR", "空断言用例不能通过审核")
    code, variables = _resolve_pytest_draft(version, pytest_code, declared_variables)
    if code is not None:
        _enforce_pytest_baseline(db, user, code, ip, declared_variables=variables, stage="approve")
        _apply_pytest_draft(version, code, variables)
    version.review_status = "confirmed"
    now = datetime.now(timezone.utc)
    db.add(ReviewEvent(version_id=version.id, action="approve", actor_id=user.id, created_at=now))
    write_audit(
        db,
        action="case.approve",
        actor_id=user.id,
        resource_type="case_version",
        resource_id=str(version.id),
        detail={"version": version.version_number, "reviewerId": str(user.id)},
        ip=ip,
    )
    return version


def reject_version(db: Session, user: User, version_id: uuid.UUID, reason: str, ip: str | None) -> TestCaseVersion:
    text = reason.strip()
    if not text:
        raise AppError(422, "VALIDATION_ERROR", "驳回必须填写原因")
    version = get_version_for_user(db, user, version_id, for_update=True)
    _require_latest(db, version)
    if version.review_status != "pending_review":
        raise AppError(409, "CONFLICT", "只有待审核用例可以驳回")
    version.review_status = "rejected"
    db.add(
        ReviewEvent(
            version_id=version.id,
            action="reject",
            reason=text,
            actor_id=user.id,
            created_at=datetime.now(timezone.utc),
        )
    )
    write_audit(
        db,
        action="case.reject",
        actor_id=user.id,
        resource_type="case_version",
        resource_id=str(version.id),
        detail={"reason": text},
        ip=ip,
    )
    return version


def _normalize_json_value(value: Any) -> Any:
    """递归规范化 JSON 值：dict 键统一为字符串、tuple 统一为 list，便于稳定比较。"""
    if isinstance(value, dict):
        return {str(key): _normalize_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(item) for item in value]
    return value


def _canonical_json(value: Any) -> str:
    """序列化为规范化 JSON 字符串：键排序消除 dict 顺序差异，列表仍按原顺序逐项比较。"""
    return json.dumps(
        _normalize_json_value(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _same_json_content(left: Any, right: Any) -> bool:
    """判断两个 JSON 值内容是否一致；相同内容（含键顺序不同）必须判为相同。"""
    return _canonical_json(left) == _canonical_json(right)


def edit_version(
    db: Session,
    user: User,
    version_id: uuid.UUID,
    *,
    name: str | None = None,
    description: str | None = None,
    scenario: str | None = None,
    basis: str | None = None,
    method: str | None = None,
    relative_path: str | None = None,
    headers: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    path_params: dict[str, Any] | None = None,
    body: Any | None = None,
    timeout_seconds: int | None = None,
    assertions: list[dict[str, Any]] | None = None,
    extract: list[dict[str, Any]] | None = None,
    dependencies: list[str] | None = None,
    ip: str | None = None,
    pytest_code: str | None = None,
    declared_variables: list[str] | None = None,
) -> TestCaseVersion:
    """编辑用例版本：可执行内容变化才新增版本，否则原地更新当前版本。

    None 表示调用方未提供该字段，沿用当前版本取值。仅修改 name/description/
    scenario/basis 等非可执行内容时，保持版本号与 review_status 不变，写一条
    action="edit" 的 ReviewEvent 与 metaOnly=true 的审计；可执行内容（见
    EXECUTABLE_FIELDS）任一变化时，新增 version_number+1 的版本，原 confirmed
    版本的新版本置为 pending_review，其余状态置为 draft。
    """
    current = get_version_for_user(db, user, version_id, for_update=True)
    _require_latest(db, current)
    if current.method == "PYTEST" and (method is not None or body is not None or relative_path is not None):
        raise AppError(422, "INVALID_SOURCE_CASE", "源码测试所属快照和路径不可修改")
    if dependencies is not None:
        case = db.get(TestCase, current.case_id)
        if str(current.case_id) in dependencies or len(set(dependencies)) != len(dependencies):
            raise AppError(422, "DEPENDENCY_INVALID", "前置用例不能重复或指向自身")
        valid = set(db.scalars(select(TestCase.id).where(
            TestCase.project_id == case.project_id, TestCase.id.in_(dependencies)
        )))
        if {str(item) for item in valid} != set(dependencies):
            raise AppError(422, "DEPENDENCY_INVALID", "前置用例必须属于同一项目")
    # 组装编辑后的完整取值：未提供的字段沿用当前版本，dict/list 复制一份避免共享引用。
    proposed: dict[str, Any] = {
        "name": name.strip() if name is not None else current.name,
        "description": description.strip() if description is not None else current.description,
        "scenario": scenario.strip() if scenario is not None else current.scenario,
        "basis": basis.strip() if basis is not None else current.basis,
        "method": method.strip() if method is not None else current.method,
        "relative_path": relative_path.strip() if relative_path is not None else current.relative_path,
        "headers": dict(headers) if headers is not None else dict(current.headers or {}),
        "query": dict(query) if query is not None else dict(current.query or {}),
        "path_params": dict(path_params) if path_params is not None else dict(current.path_params or {}),
        "body": body if body is not None else current.body,
        "timeout_seconds": int(timeout_seconds) if timeout_seconds is not None else current.timeout_seconds,
        "assertions": list(assertions) if assertions is not None else list(current.assertions or []),
        "extract": list(extract) if extract is not None else list(current.extract or []),
        "dependencies": list(dependencies) if dependencies is not None else list(current.dependencies or []),
        "pytest_code": pytest_code if pytest_code is not None else current.pytest_code,
        "declared_variables": list(
            declared_variables if declared_variables is not None else (current.declared_variables or [])
        ),
    }
    if not proposed["name"]:
        raise AppError(422, "VALIDATION_ERROR", "用例名称不能为空")
    if assertions is not None:
        try:
            for assertion in assertions:
                if assertion.get("type") in HEADER_ASSERTIONS:
                    validate_header_assertion(assertion)
        except ValueError as error:
            raise AppError(422, "VALIDATION_ERROR", str(error)) from error
    meta_values: dict[str, Any] = {
        "name": name,
        "description": description,
        "scenario": scenario,
        "basis": basis,
    }
    meta_provided = [field for field in META_FIELDS if meta_values[field] is not None]
    changed_fields = [
        field
        for field in EXECUTABLE_FIELDS
        if not _same_json_content(proposed[field], getattr(current, field))
    ]
    now = datetime.now(timezone.utc)
    if not changed_fields:
        # 仅非可执行内容变更（或可执行内容传入了与当前值相同的内容）：原地更新，不产生新版本。
        for field in meta_provided:
            setattr(current, field, proposed[field])
        db.flush()
        db.add(
            ReviewEvent(
                version_id=current.id,
                action="edit",
                reason="仅非可执行内容变更，不产生新版本",
                actor_id=user.id,
                created_at=now,
            )
        )
        write_audit(
            db,
            action="case.edit",
            actor_id=user.id,
            resource_type="case_version",
            resource_id=str(current.id),
            detail={
                "metaOnly": True,
                "version": current.version_number,
                "reviewStatus": current.review_status,
                "changedFields": list(meta_provided),
            },
            ip=ip,
        )
        return current
    next_status = "pending_review" if current.review_status == "confirmed" else "draft"
    latest_number = db.scalar(
        select(func.max(TestCaseVersion.version_number)).where(TestCaseVersion.case_id == current.case_id)
    )
    created = TestCaseVersion(
        case_id=current.case_id,
        version_number=int(latest_number or 1) + 1,
        spec_version=current.spec_version,
        name=proposed["name"],
        description=proposed["description"],
        scenario=proposed["scenario"],
        basis=proposed["basis"],
        method=proposed["method"],
        relative_path=proposed["relative_path"],
        headers=proposed["headers"],
        query=proposed["query"],
        path_params=proposed["path_params"],
        body=proposed["body"],
        timeout_seconds=proposed["timeout_seconds"],
        assertions=proposed["assertions"],
        extract=proposed["extract"],
        dependencies=proposed["dependencies"],
        # US-07.2：修改后的新版本继承草稿（未显式改草稿时沿用），
        # 使"修改后需重新审核"仍然受同一套门禁约束。
        pytest_code=proposed["pytest_code"],
        declared_variables=proposed["declared_variables"],
        review_status=next_status,
        enabled=True,
        origin=current.origin,
        created_by=user.id,
        created_at=now,
    )
    db.add(created)
    db.flush()
    db.add(
        ReviewEvent(
            version_id=created.id,
            action="edit",
            actor_id=user.id,
            reason="可执行内容变更产生新版本",
            created_at=now,
        )
    )
    write_audit(
        db,
        action="case.edit",
        actor_id=user.id,
        resource_type="case_version",
        resource_id=str(created.id),
        detail={
            "fromVersion": current.version_number,
            "reviewStatus": next_status,
            "metaOnly": False,
            "changedFields": changed_fields,
        },
        ip=ip,
    )
    return created


def executable_versions(db: Session, project_id: uuid.UUID) -> list[TestCaseVersion]:
    chosen: list[TestCaseVersion] = []
    disabled_cases = set(db.scalars(
        select(TestCase.id).join(ApiEndpoint, TestCase.endpoint_id == ApiEndpoint.id)
        .where(TestCase.project_id == project_id, ApiEndpoint.disabled.is_(True))
    ))
    for version in latest_versions(db, project_id):
        if version.case_id in disabled_cases:
            continue
        if version.method != "PYTEST" and version.review_status == "confirmed" and version.enabled and version.assertions:
            chosen.append(version)
    return chosen


def create_run(
    db: Session,
    user: User,
    project_id: uuid.UUID,
    *,
    confirm_writes: bool,
    ip: str | None,
    versions: list[TestCaseVersion] | None = None,
    suite_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    coverage_endpoint: str | None = None,
) -> TestRun:
    from app.modules.platform.service import prepare_run

    return prepare_run(
        db,
        user,
        project_id,
        confirm_writes=confirm_writes,
        ip=ip,
        versions=versions,
        suite_id=suite_id,
        idempotency_key=idempotency_key,
        coverage_endpoint=coverage_endpoint,
    )


def _create_run_body(
    db: Session,
    user: User,
    project: Project,
    versions: list[TestCaseVersion],
    *,
    confirm_writes: bool,
    ip: str | None,
    suite_id: uuid.UUID | None,
    base_url: str,
    coverage_endpoint: str | None = None,
) -> TestRun:
    assert_base_url_allowed(base_url)
    active = db.scalar(
        select(TestRun).where(TestRun.project_id == project.id, TestRun.status.in_(ACTIVE_RUN)).limit(1)
    )
    if active is not None:
        raise AppError(409, "RUN_IN_PROGRESS", "该项目已有未结束的执行任务")
    if not versions:
        raise AppError(422, "VALIDATION_ERROR", "没有已确认且带断言的用例可执行")
    if suite_id is not None and db.scalar(
        select(TestCase.id).join(ApiEndpoint, TestCase.endpoint_id == ApiEndpoint.id)
        .where(TestCase.id.in_([item.case_id for item in versions]), ApiEndpoint.disabled.is_(True))
        .limit(1)
    ):
        raise AppError(422, "VALIDATION_ERROR", "用例集包含已停用接口，请先更新用例集")
    writes = [item for item in versions if item.method in WRITE_METHODS]
    if writes and not confirm_writes:
        raise AppError(
            409,
            "WRITE_CONFIRMATION_REQUIRED",
            f"该执行包含 {len(writes)} 条写操作用例，确认后才会入队",
            details={
                "operations": [
                    {"name": item.name, "method": item.method, "path": item.relative_path} for item in writes
                ]
            },
        )
    from app.execution.variables import order_versions

    ordered = order_versions(versions)
    origins = {str(item.origin or "") for item in ordered}
    provider_name = "llm" if "llm" in origins else "mock"
    model_name = None
    if provider_name == "llm":
        from app.core.config import get_settings

        model_name = get_settings().llm_model
    snapshot = {
        "baseUrl": base_url,
        "envLabel": project.env_label,
        "caseVersionIds": [str(item.id) for item in ordered],
        "specVersions": sorted({item.spec_version for item in ordered}),
        "provider": provider_name,
        "model": model_name,
        "suiteId": str(suite_id) if suite_id else None,
    }
    guidance = _run_detection_guidance(db, project.id, ordered)
    if guidance:
        snapshot["detectionGuidance"] = guidance
    # US-08.3：覆盖率地址随任务冻结进快照，执行时不再读配置，保证可复现。
    # 空串按"未配置"处理，最终落 None。
    from app.core.config import get_settings as _get_settings

    resolved_coverage = (coverage_endpoint or "").strip() or (_get_settings().coverage_endpoint or "").strip() or None
    snapshot["coverageEndpoint"] = resolved_coverage
    if project.site_scan:
        snapshot["siteScan"] = project.site_scan
    run = TestRun(
        project_id=project.id,
        status="queued",
        snapshot=snapshot,
        total_count=len(ordered),
        confirm_writes=confirm_writes,
        suite_id=suite_id,
        created_by=user.id,
        created_at=datetime.now(timezone.utc),
    )
    db.add(run)
    db.flush()
    write_audit(
        db,
        action="run.create",
        actor_id=user.id,
        resource_type="test_run",
        resource_id=str(run.id),
        detail={"total": len(ordered), "writes": len(writes)},
        ip=ip,
    )
    return run


def _run_detection_guidance(
    db: Session, project_id: uuid.UUID, versions: list[TestCaseVersion],
) -> list[dict[str, Any]]:
    case_tasks = {
        case_id: (task_id, guidance)
        for case_id, task_id, guidance in db.execute(
            select(TestCase.id, GenerationTask.id, GenerationTask.detection_guidance)
            .join(GenerationTask, TestCase.generation_task_id == GenerationTask.id)
            .where(
                TestCase.id.in_({version.case_id for version in versions}),
                GenerationTask.project_id == project_id,
                GenerationTask.provider == "llm",
                GenerationTask.detection_guidance.is_not(None),
            )
        )
    }
    groups: dict[uuid.UUID, dict[str, Any]] = {}
    for version in versions:
        if version.case_id not in case_tasks:
            continue
        task_id, guidance = case_tasks[version.case_id]
        group = groups.setdefault(task_id, {"generationTaskId": str(task_id), "guidance": guidance, "caseVersionIds": []})
        group["caseVersionIds"].append(str(version.id))
    return list(groups.values())


def assert_base_url_allowed(base_url: str) -> None:
    from app.execution.ssrf import assert_target_allowed

    assert_target_allowed(base_url)


def list_runs(db: Session, user: User, project_id: uuid.UUID) -> list[TestRun]:
    get_owned_project(db, user, project_id)
    return list(
        db.scalars(select(TestRun).where(TestRun.project_id == project_id).order_by(TestRun.created_at.desc())).all()
    )


def get_run(db: Session, user: User, run_id: uuid.UUID) -> TestRun:
    run = db.get(TestRun, run_id)
    if run is None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    get_owned_project(db, user, run.project_id)
    return run


def run_payload(
    db: Session,
    run: TestRun,
    *,
    project_name: str | None = None,
    with_response_body: bool = True,
) -> dict[str, object]:
    rate, text = pass_rate(run.passed_count, run.assertion_failed_count)
    results = list(db.scalars(select(RunResult).where(RunResult.run_id == run.id).order_by(RunResult.ordinal)).all())
    return {
        "id": str(run.id),
        "projectId": str(run.project_id),
        "projectName": project_name,
        "status": run.status,
        "totalCount": run.total_count,
        "executedCount": run.executed_count,
        "passedCount": run.passed_count,
        "assertionFailedCount": run.assertion_failed_count,
        "executionErrorCount": run.execution_error_count,
        "skippedCount": run.skipped_count,
        "passRate": rate,
        "passRateText": text,
        "confirmWrites": run.confirm_writes,
        "abortReason": run.abort_reason,
        "snapshot": run.snapshot,
        "coverage": run.coverage,
        "createdAt": run.created_at.isoformat(),
        "startedAt": run.started_at.isoformat() if run.started_at else None,
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
        "results": [
            {
                "id": str(item.id),
                "caseVersionId": str(item.case_version_id),
                "ordinal": item.ordinal,
                "status": item.status,
                "request": item.request,
                "responseStatus": item.response_status,
                # 响应体最长 20000 字符；列表轮询场景不需要，按需省略以减小响应体积。
                "responseBody": item.response_body if with_response_body else None,
                "errorClass": item.error_class,
                "errorMessage": item.error_message,
                "assertionResults": item.assertion_results,
                "attemptCount": item.attempt_count,
            }
            for item in results
        ],
    }


def cancel_run(db: Session, user: User, run_id: uuid.UUID, ip: str | None) -> TestRun:
    run = get_run(db, user, run_id)
    db.refresh(run, with_for_update=True)
    if run.status in {"succeeded", "failed", "aborted", "cancelled"}:
        raise AppError(409, "CONFLICT", "任务已结束，不能取消")
    if run.status == "queued":
        run.status = "cancelled"
        run.finished_at = datetime.now(timezone.utc)
        run.abort_reason = "用户取消"
        _write_report(db, run)
    else:
        run.status = "cancelling"
        run.cancel_requested = True
    write_audit(db, action="run.cancel", actor_id=user.id, resource_type="test_run", resource_id=str(run.id), ip=ip)
    return run


def report_for_run(db: Session, user: User, run_id: uuid.UUID) -> DataReport:
    run = get_run(db, user, run_id)
    report = db.scalar(select(DataReport).where(DataReport.run_id == run.id))
    if report is None:
        raise AppError(404, "NOT_FOUND", "报告尚未生成")
    return report


def report_payload(report: DataReport) -> dict[str, object]:
    return {
        "id": str(report.id),
        "runId": str(report.run_id),
        "aiStatus": report.ai_status,
        "aiMessage": report.ai_message,
        "createdAt": report.created_at.isoformat(),
        "evidenceExpiresAt": report.payload.get("evidenceExpiresAt"),
        "data": report.payload,
    }


def list_reports(db: Session, user: User, project_id: uuid.UUID) -> list[dict[str, object]]:
    get_owned_project(db, user, project_id)
    runs = list(db.scalars(select(TestRun.id).where(TestRun.project_id == project_id)).all())
    if not runs:
        return []
    reports = list(
        db.scalars(select(DataReport).where(DataReport.run_id.in_(runs)).order_by(DataReport.created_at.desc())).all()
    )
    # 列表只返回索引所需的字段；完整明细（含响应体）由 GET /runs/{id}/report 单独获取，
    # 避免把每份报告的全部 payload 都塞进列表响应。
    return [
        {
            "id": str(item.id),
            "runId": str(item.run_id),
            "aiStatus": item.ai_status,
            "createdAt": item.created_at.isoformat(),
        }
        for item in reports
    ]


def _model_report(db: Session, payload: dict[str, Any]) -> tuple[str, str, str | None]:
    from app.modules.ai.llm_provider import apply_triage
    from app.modules.system_settings.service import report_model_settings

    settings = report_model_settings(db)
    key = settings.llm_api_key.strip()
    if not key:
        raise AppError(422, "MODEL_NOT_CONFIGURED", "请在当前实例的系统配置中填写模型 API 密钥")
    status, message = apply_triage(payload, base_url=settings.llm_base_url, model=settings.llm_model, api_key=key)
    return status, message, settings.llm_model


def regenerate_report_analysis(db: Session, user: User, run_id: uuid.UUID) -> DataReport:
    run = get_run(db, user, run_id)
    report = db.scalar(select(DataReport).where(DataReport.run_id == run.id).with_for_update())
    if report is None:
        raise AppError(404, "NOT_FOUND", "报告尚未生成")
    _apply_report_analysis(db, report)
    return report


def _apply_report_analysis(db: Session, report: DataReport) -> None:
    status, message, model = _model_report(db, report.payload)
    # A transient retry failure should not discard an already completed analysis.
    if status == "failed" and report.ai_status == "succeeded":
        raise AppError(502, "REPORT_MODEL_FAILED", message)
    report.ai_status = status
    report.ai_message = message
    report.payload = {**report.payload, "aiModel": model}
    db.flush()


def process_next_report_analysis(db: Session) -> bool:
    report = db.scalar(
        select(DataReport)
        .where(DataReport.ai_status == "pending")
        .order_by(DataReport.created_at, DataReport.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if report is None:
        return False
    try:
        _apply_report_analysis(db, report)
    except AppError as error:
        if error.code != "MODEL_NOT_CONFIGURED":
            raise
        report.ai_status = "failed"
        report.ai_message = error.message
    return True


def _write_report(db: Session, run: TestRun) -> DataReport:
    existing = db.scalar(select(DataReport).where(DataReport.run_id == run.id))
    if existing is not None:
        return existing
    rate, text = pass_rate(run.passed_count, run.assertion_failed_count)
    results = list(db.scalars(select(RunResult).where(RunResult.run_id == run.id).order_by(RunResult.ordinal)).all())
    version_ids = [item.case_version_id for item in results]
    version_map: dict[uuid.UUID, TestCaseVersion] = {}
    if version_ids:
        version_map = {
            item.id: item
            for item in db.scalars(select(TestCaseVersion).where(TestCaseVersion.id.in_(version_ids))).all()
        }
    payload = {
        "runId": str(run.id),
        "projectId": str(run.project_id),
        "status": run.status,
        "snapshot": run.snapshot,
        "totalCount": run.total_count,
        "executedCount": run.executed_count,
        "passedCount": run.passed_count,
        "assertionFailedCount": run.assertion_failed_count,
        "executionErrorCount": run.execution_error_count,
        "skippedCount": run.skipped_count,
        "passRate": rate,
        "passRateText": text,
        "abortReason": run.abort_reason,
        "coverage": run.coverage,
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
        "results": [
            {
                "caseVersionId": str(item.case_version_id),
                "name": version_map[item.case_version_id].name if item.case_version_id in version_map else "",
                "scenario": version_map[item.case_version_id].scenario if item.case_version_id in version_map else "",
                "method": version_map[item.case_version_id].method if item.case_version_id in version_map else None,
                "path": version_map[item.case_version_id].relative_path if item.case_version_id in version_map else None,
                "status": item.status,
                "responseStatus": item.response_status,
                "errorClass": item.error_class,
                "errorMessage": item.error_message,
                "assertionResults": item.assertion_results,
                "request": item.request,
                "responseBody": item.response_body,
            }
            for item in results
        ],
    }
    from app.modules.system_settings.service import report_model_settings

    if report_model_settings(db).llm_api_key.strip():
        ai_status = "pending"
        ai_message = "数据报告已生成，模型研判正在排队。"
    else:
        from app.modules.ai.mock_triage import MockTriageProvider

        ai_status = "mock"
        ai_message = MockTriageProvider().triage(payload)
    from app.modules.testing.artifacts import ArtifactStore

    created_at = datetime.now(timezone.utc)
    store = ArtifactStore()
    expires_at = created_at + store.retention
    payload["evidenceExpiresAt"] = expires_at.isoformat()
    store.archive(db, run.id, payload, expires_at)
    report = DataReport(
        run_id=run.id,
        payload=payload,
        ai_status=ai_status,
        ai_message=ai_message,
        created_at=created_at,
    )
    db.add(report)
    db.flush()
    from app.modules.platform.service import notify, record_defect_candidates

    abnormal = run.status in {"failed", "aborted"} or run.execution_error_count > 0
    elapsed = (run.finished_at or created_at) - (run.started_at or run.created_at)
    summary = (f"通过 {run.passed_count}，失败 {run.assertion_failed_count}，"
               f"执行错误 {run.execution_error_count}，耗时 {elapsed.total_seconds():.1f} 秒")
    if run.status == "cancelled":
        summary = "已取消 · " + summary
    notify(db, run.created_by, run.project_id, "error" if abnormal else "completed", run.id, summary)
    record_defect_candidates(db, run)
    return report


def validate_generated_case(case: dict[str, Any], contract: dict[str, Any]) -> None:
    name = str(case.get("name") or "未命名")
    method = str(case.get("method") or "")
    if method not in METHODS:
        raise ValueError(f"用例「{name}」: 无效请求方法 {method!r}")
    if contract.get("method") and method != str(contract["method"]).upper():
        raise ValueError(f"用例「{name}」: 请求方法 {method!r} 与契约不一致")
    assertions = case.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        raise ValueError(f"用例「{name}」: 无断言用例")
    allowed = {"statusCode", "jsonType", "equals", "range"} | HEADER_ASSERTIONS
    for assertion in assertions:
        kind = assertion.get("type") if isinstance(assertion, dict) else None
        if kind not in allowed:
            raise ValueError(f"用例「{name}」: 不支持的断言类型 {kind!r}")
        if kind in HEADER_ASSERTIONS:
            validate_header_assertion(assertion)
        responses = contract.get("responses") or {}
        if kind == "statusCode" and responses:
            expected = assertion.get("expected")
            if type(expected) is not int or not 100 <= expected <= 599:
                raise ValueError(f"用例「{name}」: 状态码断言必须为有效整数")
            declared = {str(code).upper() for code in responses}
            if not {str(expected), f"{expected // 100}XX", "DEFAULT"} & declared:
                raise ValueError(f"用例「{name}」: 状态码 {expected} 未在契约声明")
    if case.get("relativePath") != contract.get("path"):
        raise ValueError(
            f"用例「{name}」: 路径 {case.get('relativePath')!r} 与契约 {contract.get('path')!r} 不一致"
        )
    blob = str(case)
    if "{{" in blob:
        raise ValueError(f"用例「{name}」: 存在未声明变量")


def partition_generated_cases(
    cases: list[Any], contract: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    from app.modules.ai.llm_provider import normalize_generated_case

    accepted: list[dict[str, Any]] = []
    errors: list[str] = []
    fingerprints: set[str] = set()
    for item in cases:
        if not isinstance(item, dict):
            errors.append("用例「未命名」: 不是对象")
            continue
        try:
            normalized = normalize_generated_case(item)
            validate_generated_case(normalized, contract)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        fingerprint = json.dumps(
            [normalized[field] for field in ("method", "relativePath", "headers", "query", "pathParams", "body")]
            + [sorted(json.dumps(item, sort_keys=True) for item in normalized["assertions"])],
            sort_keys=True,
        )
        if fingerprint in fingerprints:
            continue
        fingerprints.add(fingerprint)
        accepted.append(normalized)
        if len(accepted) >= GENERATION_CASE_GOAL:
            break
    return accepted, errors


def complete_llm_drafts(
    drafts: list[dict[str, Any]], contract: dict[str, Any], project_name: str
) -> list[dict[str, Any]]:
    if len(drafts) >= GENERATION_CASE_GOAL or not contract.get("query"):
        return drafts
    rule_cases = MockGenerationProvider().generate(project_name=project_name, contract=contract)
    variants = [case for case in rule_cases if case["scenario"] == QUERY_COVERAGE_SCENARIO]
    if not variants:
        return drafts
    accepted, _ = partition_generated_cases([*drafts, rule_cases[0], *variants], contract)
    return accepted


def process_generation_task(db: Session, task_id: uuid.UUID, provider: Any = None) -> None:
    from app.modules.ai.llm_provider import LLMGenerationProvider, provider_from_settings

    if provider is None:
        provider = provider_from_settings(db)
    task = db.get(GenerationTask, task_id)
    if task is None:
        return
    if task.status == "queued":
        task.status = "running"
        task.started_at = datetime.now(timezone.utc)
    elif task.status != "running":
        return
    task.provider = str(getattr(provider, "name", None) or "mock")
    model_name = getattr(provider, "model", None)
    task.model_name = str(model_name) if model_name else None
    db.commit()
    project = db.get(Project, task.project_id)
    target_ids = list(
        db.scalars(select(GenerationTarget.id).where(GenerationTarget.task_id == task.id, GenerationTarget.status == "queued")).all()
    )
    for target_id in target_ids:
        last_error = ""
        saved = False
        for _attempt in (1, 2):
            target = db.get(GenerationTarget, target_id)
            endpoint = db.get(ApiEndpoint, target.endpoint_id) if target else None
            if target is None or endpoint is None or project is None:
                last_error = "接口不存在"
                break
            if target.attempts >= 2:
                last_error = "生成在重试期间中断，请重新提交生成任务"
                break
            db.refresh(project)
            db.refresh(endpoint)
            if project.status == "archived" or endpoint.disabled:
                last_error = "项目已归档或接口已停用"
                break
            spec_version = endpoint.spec_version
            target.attempts += 1
            db.commit()
            # US-10.2：调用前统一校验预算，修正与传输重试共享同一份操作级调用预算。
            meter = GenerationCallMeter(
                db,
                operation_key=generation_operation_key(task.id, target_id),
                model=str(task.model_name or getattr(provider, "model", None) or provider.name),
                prompt_version=str(getattr(provider, "prompt_version", "generate-v1")),
                strategy="retry-correction-shared-budget",
                input_version=f"spec:{spec_version}",
                provider=provider,
            )
            started = time.monotonic()
            try:
                generation_options = {}
                if isinstance(provider, LLMGenerationProvider) and task.detection_guidance:
                    generation_options["detection_guidance"] = task.detection_guidance
                meter.reserve()
                drafted = provider.generate(project_name=project.name, contract=endpoint.contract, **generation_options)
                accepted, errors = partition_generated_cases(list(drafted or []), endpoint.contract)
                if isinstance(provider, LLMGenerationProvider):
                    accepted = complete_llm_drafts(accepted, endpoint.contract, project.name)
                if not accepted:
                    raise ValueError("；".join(errors) if errors else "生成结果为空")
                # 等待模型期间不占用项目锁，落库前再次校验资产版本和归档状态。
                db.refresh(project, with_for_update=True)
                db.refresh(endpoint)
                if project.status == "archived" or endpoint.disabled or endpoint.spec_version != spec_version:
                    last_error = "生成期间项目已归档或接口已变更，请重新生成"
                    db.rollback()
                    break
                for item in accepted:
                    _store_draft(db, project, endpoint, item, task)
                current = db.get(GenerationTarget, target_id)
                if current is None:
                    raise ValueError("生成目标丢失")
                current.status = "succeeded"
                current.error = ("部分用例未采用：" + "；".join(errors))[:500] if errors else None
                db.commit()
                meter.record(result="succeeded", duration_ms=elapsed_ms(started))
                saved = True
                break
            except ModelLimitExceeded as exc:
                db.rollback()
                meter.record(result="rejected", failure_reason=exc.code, duration_ms=elapsed_ms(started))
                last_error = f"[{exc.code}] {exc.message}"
                break  # 预算拒绝不重试，也不删除其他已生成草稿
            except Exception as exc:
                db.rollback()
                meter.record(
                    result="failed",
                    failure_reason=classify_model_failure(exc),
                    duration_ms=elapsed_ms(started),
                )
                last_error = str(exc)
        if not saved:
            current = db.get(GenerationTarget, target_id)
            if current is not None and current.status != "succeeded":
                current.status = "failed"
                current.error = last_error[:500]
                db.commit()
    task = db.get(GenerationTask, task_id)
    if task is None:
        return
    failed = db.scalar(
        select(func.count()).select_from(GenerationTarget).where(
            GenerationTarget.task_id == task.id, GenerationTarget.status == "failed"
        )
    )
    succeeded = db.scalar(
        select(func.count()).select_from(GenerationTarget).where(
            GenerationTarget.task_id == task.id, GenerationTarget.status == "succeeded"
        )
    )
    task.status = "failed" if succeeded == 0 and failed else "succeeded"
    task.error = "部分接口生成失败" if failed and succeeded else None
    task.finished_at = datetime.now(timezone.utc)
    db.commit()


def _store_draft(db: Session, project: Project, endpoint: ApiEndpoint, item: dict[str, Any], task: GenerationTask) -> None:
    case = TestCase(
        project_id=project.id, endpoint_id=endpoint.id, generation_task_id=task.id,
        created_at=datetime.now(timezone.utc),
    )
    db.add(case)
    db.flush()
    db.add(
        TestCaseVersion(
            case_id=case.id,
            version_number=1,
            spec_version=endpoint.spec_version,
            name=str(item["name"])[:200],
            description=str(item.get("description") or ""),
            scenario=str(item.get("scenario") or ""),
            basis=str(item.get("basis") or ""),
            method=str(item["method"]),
            relative_path=str(item["relativePath"]),
            headers=item.get("headers") or {},
            query=item.get("query") or {},
            path_params=item.get("pathParams") or {},
            body=item.get("body"),
            timeout_seconds=int(item.get("timeout") or 30),
            assertions=list(item.get("assertions") or []),
            review_status="draft",
            enabled=True,
            origin=str(item.get("origin") or "mock"),
            created_by=task.created_by,
            created_at=datetime.now(timezone.utc),
        )
    )
    db.flush()


def claim_run(db: Session, worker_id: str) -> uuid.UUID | None:
    run = db.scalar(
        select(TestRun)
        .where(TestRun.status == "queued")
        .order_by(TestRun.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if run is None:
        return None
    from datetime import timedelta

    from app.core.clock import utcnow

    now = utcnow()
    run.status = "running"
    run.worker_id = worker_id
    run.started_at = run.started_at or now
    run.heartbeat_at = now
    run.lease_expires_at = now + timedelta(seconds=60)
    run.fencing_token = int(run.fencing_token or 0) + 1
    db.commit()
    return run.id
