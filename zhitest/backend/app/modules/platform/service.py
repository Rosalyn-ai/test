from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.errors import AppError
from app.models.platform import (
    DefectCandidate,
    IdempotencyRecord,
    Notification,
    ProjectEnvironment,
    ProjectMember,
    Schedule,
    ScheduleEvent,
    Suite,
    SuiteItem,
)
from app.models.project import Project
from app.models.testing import ApiEndpoint, RunResult, TestCase, TestCaseVersion, TestRun
from app.models.user import User
from app.modules.audit.service import write_audit
from app.modules.projects.service import get_owned_project, get_writable_project, validate_base_url
from app.modules.testing.service import (
    ACTIVE_RUN,
    WRITE_METHODS,
    _create_run_body,
    executable_versions,
    latest_versions,
)

_IDEMPOTENCY_HOURS = 24


def prepare_run(
    db: Session,
    user: User,
    project_id: uuid.UUID,
    *,
    confirm_writes: bool,
    ip: str | None,
    versions: list[TestCaseVersion] | None,
    suite_id: uuid.UUID | None,
    idempotency_key: str | None,
    coverage_endpoint: str | None = None,
) -> TestRun:
    project = get_owned_project(db, user, project_id)
    db.refresh(project, with_for_update=True)
    _reject_archived(project)
    _reject_readonly(db, user, project)
    chosen = versions if versions is not None else executable_versions(db, project.id)
    base_url = active_base_url(db, project)
    digest = _request_hash(project.id, suite_id, confirm_writes, [str(item.id) for item in chosen])
    if idempotency_key:
        existing = _idempotent_run(db, user, idempotency_key, digest)
        if existing is not None:
            return existing
    run = _create_run_body(
        db,
        user,
        project,
        chosen,
        confirm_writes=confirm_writes,
        ip=ip,
        suite_id=suite_id,
        base_url=base_url,
        coverage_endpoint=coverage_endpoint,
    )
    if idempotency_key:
        run.idempotency_key = idempotency_key[:128]
        db.add(
            IdempotencyRecord(
                user_id=user.id,
                idem_key=idempotency_key[:200],
                request_hash=digest,
                run_id=run.id,
                expires_at=utcnow() + timedelta(hours=_IDEMPOTENCY_HOURS),
            )
        )
        db.flush()
    return run


def active_base_url(db: Session, project: Project) -> str:
    env = db.scalar(
        select(ProjectEnvironment).where(
            ProjectEnvironment.project_id == project.id,
            ProjectEnvironment.is_active.is_(True),
        )
    )
    return env.base_url if env is not None else project.base_url


def preview_openapi(raw: str) -> dict[str, Any]:
    from app.modules.ai.openapi_parser import parse_openapi_document

    try:
        return parse_openapi_document(raw, include_empty_errors=True)
    except ValueError as exc:
        raise AppError(422, "VALIDATION_ERROR", str(exc)) from exc


def preview_project_openapi(db: Session, project_id: uuid.UUID, raw: str) -> dict[str, Any]:
    parsed = preview_openapi(raw)
    if parsed["errors"]:
        return {**parsed, "diff": None}

    current = db.scalars(
        select(ApiEndpoint).where(ApiEndpoint.project_id == project_id, ApiEndpoint.disabled.is_(False))
    ).all()
    existing = {(endpoint.method, endpoint.path): endpoint.contract for endpoint in current}
    incoming = {(item["method"], item["path"]): item for item in parsed["endpoints"]}
    existing_keys = existing.keys()
    incoming_keys = incoming.keys()
    added = incoming_keys - existing_keys
    missing = existing_keys - incoming_keys
    changed = {key for key in existing_keys & incoming_keys if existing[key] != incoming[key]}
    return {
        **parsed,
        "diff": {
            "added": [{"method": method, "path": path} for method, path in sorted(added)],
            "changed": [{"method": method, "path": path} for method, path in sorted(changed)],
            "missing": [{"method": method, "path": path} for method, path in sorted(missing)],
        },
    }


def confirm_openapi(db: Session, user: User, project_id: uuid.UUID, raw: str, ip: str | None) -> dict[str, Any]:
    project = get_writable_project(db, user, project_id)
    parsed = preview_openapi(raw)
    if parsed["errors"]:
        raise AppError(422, "VALIDATION_ERROR", "接口文档存在错误，未导入", parsed["errors"])
    endpoints = db.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)).all()
    existing = {(endpoint.method, endpoint.path): endpoint for endpoint in endpoints}
    incoming = {(item["method"], item["path"]): item for item in parsed["endpoints"]}
    saved = 0
    for key, item in incoming.items():
        endpoint = existing.get(key)
        if endpoint is None:
            endpoint = ApiEndpoint(
                project_id=project.id,
                spec_version=1,
                method=key[0],
                path=key[1],
                summary=str(item.get("summary") or "")[:200],
                contract=item,
                disabled=False,
                created_at=utcnow(),
            )
            db.add(endpoint)
        elif endpoint.contract != item:
            endpoint.spec_version += 1
            endpoint.contract = item
            endpoint.summary = str(item.get("summary") or "")[:200]
            endpoint.disabled = False
            _mark_cases_for_review(db, endpoint)
        elif endpoint.disabled:
            endpoint.disabled = False
        else:
            continue
        saved += 1
    disabled = 0
    for key, endpoint in existing.items():
        if key not in incoming and not endpoint.disabled:
            endpoint.disabled = True
            _mark_cases_for_review(db, endpoint)
            disabled += 1
    db.flush()
    write_audit(
        db,
        action="openapi.confirm",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={"saved": saved, "disabled": disabled, "errors": len(parsed["errors"])},
        ip=ip,
    )
    return {"saved": saved, "disabled": disabled, "errors": parsed["errors"]}


def _mark_cases_for_review(db: Session, endpoint: ApiEndpoint) -> None:
    cases = list(db.scalars(select(TestCase).where(TestCase.endpoint_id == endpoint.id)).all())
    for case in cases:
        latest = db.scalar(
            select(TestCaseVersion)
            .where(TestCaseVersion.case_id == case.id)
            .order_by(TestCaseVersion.version_number.desc())
            .limit(1)
        )
        if latest is None or latest.review_status != "confirmed":
            continue
        db.add(
            TestCaseVersion(
                case_id=case.id,
                version_number=latest.version_number + 1,
                spec_version=endpoint.spec_version,
                name=latest.name,
                description=latest.description,
                scenario=latest.scenario,
                basis="接口已从契约中移除，需要重新审核。" if endpoint.disabled else "接口契约已更新，需要重新审核。历史执行仍指向旧版本。",
                method=latest.method,
                relative_path=latest.relative_path,
                headers=latest.headers,
                query=latest.query,
                path_params=latest.path_params,
                body=latest.body,
                timeout_seconds=latest.timeout_seconds,
                assertions=latest.assertions,
                extract=list(latest.extract or []),
                dependencies=list(latest.dependencies or []),
                review_status="pending_review",
                enabled=latest.enabled,
                origin=latest.origin,
                created_by=latest.created_by,
                created_at=utcnow(),
            )
        )


def create_suite(
    db: Session,
    user: User,
    project_id: uuid.UUID,
    *,
    name: str,
    case_ids: list[uuid.UUID],
    is_regression: bool,
) -> Suite:
    project = get_owned_project(db, user, project_id)
    if not name.strip():
        raise AppError(422, "VALIDATION_ERROR", "用例集名称不能为空")
    suite = Suite(project_id=project.id, name=name.strip(), is_regression=is_regression, created_at=utcnow())
    db.add(suite)
    try:
        db.flush()
    except IntegrityError as exc:
        raise AppError(409, "CONFLICT", "用例集名称已存在") from exc
    for index, case_id in enumerate(case_ids):
        case = db.get(TestCase, case_id)
        if case is None or case.project_id != project.id:
            raise AppError(404, "NOT_FOUND", "用例不存在")
        db.add(SuiteItem(suite_id=suite.id, case_id=case.id, position=index))
    db.flush()
    return suite


def suite_versions(db: Session, suite: Suite) -> list[TestCaseVersion]:
    items = list(
        db.scalars(select(SuiteItem).where(SuiteItem.suite_id == suite.id).order_by(SuiteItem.position)).all()
    )
    versions: list[TestCaseVersion] = []
    for item in items:
        version = db.scalar(
            select(TestCaseVersion)
            .where(TestCaseVersion.case_id == item.case_id)
            .order_by(TestCaseVersion.version_number.desc())
            .limit(1)
        )
        if version is None or version.method == "PYTEST" or version.review_status != "confirmed" or not version.assertions:
            raise AppError(422, "VALIDATION_ERROR", "用例集包含未确认或空断言用例")
        versions.append(version)
    return versions


def list_suites(db: Session, user: User, project_id: uuid.UUID) -> list[dict[str, Any]]:
    get_owned_project(db, user, project_id)
    suites = list(db.scalars(select(Suite).where(Suite.project_id == project_id).order_by(Suite.created_at)).all())
    payload = []
    for suite in suites:
        items = list(
            db.scalars(select(SuiteItem).where(SuiteItem.suite_id == suite.id).order_by(SuiteItem.position)).all()
        )
        payload.append(
            {
                "id": str(suite.id),
                "name": suite.name,
                "isRegression": suite.is_regression,
                "caseIds": [str(item.case_id) for item in items],
            }
        )
    return payload


def environment_payload(env: ProjectEnvironment) -> dict[str, Any]:
    return {
        "id": str(env.id),
        "name": env.name,
        "baseUrl": env.base_url,
        "isActive": env.is_active,
        "createdAt": env.created_at.isoformat(),
    }


def list_environments(db: Session, user: User, project_id: uuid.UUID) -> list[dict[str, Any]]:
    get_owned_project(db, user, project_id)
    rows = list(
        db.scalars(
            select(ProjectEnvironment).where(ProjectEnvironment.project_id == project_id).order_by(ProjectEnvironment.created_at)
        ).all()
    )
    return [environment_payload(item) for item in rows]


def add_environment(db: Session, user: User, project_id: uuid.UUID, name: str, base_url: str) -> ProjectEnvironment:
    project = get_owned_project(db, user, project_id)
    cleaned = name.strip()
    if not cleaned:
        raise AppError(422, "VALIDATION_ERROR", "环境名称必填")
    env = ProjectEnvironment(
        project_id=project.id,
        name=cleaned,
        base_url=validate_base_url(base_url),
        is_active=False,
        created_at=utcnow(),
    )
    db.add(env)
    try:
        db.flush()
    except IntegrityError as exc:
        raise AppError(409, "CONFLICT", "环境名称已存在") from exc
    return env


def delete_environment(db: Session, user: User, project_id: uuid.UUID, environment_id: uuid.UUID) -> None:
    get_owned_project(db, user, project_id)
    env = db.get(ProjectEnvironment, environment_id)
    if env is None or env.project_id != project_id:
        raise AppError(404, "NOT_FOUND", "环境不存在")
    db.delete(env)


def activate_environment(db: Session, user: User, project_id: uuid.UUID, environment_id: uuid.UUID) -> None:
    get_owned_project(db, user, project_id)
    rows = list(db.scalars(select(ProjectEnvironment).where(ProjectEnvironment.project_id == project_id)).all())
    found = False
    for row in rows:
        row.is_active = row.id == environment_id
        found = found or row.is_active
    if not found:
        raise AppError(404, "NOT_FOUND", "环境不存在")


def archive_project(db: Session, user: User, project_id: uuid.UUID) -> Project:
    project = get_owned_project(db, user, project_id)
    project.status = "archived"
    return project


def restore_project(db: Session, user: User, project_id: uuid.UUID) -> Project:
    project = get_owned_project(db, user, project_id)
    project.status = "active"
    return project


def delete_project(db: Session, user: User, project_id: uuid.UUID, *, confirm: bool) -> None:
    project = get_owned_project(db, user, project_id)
    if not confirm:
        raise AppError(422, "VALIDATION_ERROR", "删除项目需要确认")
    active = db.scalar(select(TestRun).where(TestRun.project_id == project.id, TestRun.status.in_(ACTIVE_RUN)))
    if active is not None:
        raise AppError(409, "RUN_IN_PROGRESS", "存在活动任务，不能删除项目")
    db.delete(project)


def add_member(db: Session, user: User, project_id: uuid.UUID, username: str, role: str) -> ProjectMember:
    project = get_owned_project(db, user, project_id)
    if role not in {"tester", "readonly"}:
        raise AppError(422, "VALIDATION_ERROR", "角色只能是 tester 或 readonly")
    member_user = db.scalar(select(User).where(User.username == username.strip()))
    if member_user is None:
        raise AppError(404, "NOT_FOUND", "用户不存在")
    if member_user.id == project.owner_id:
        raise AppError(409, "CONFLICT", "项目所有者不需要再添加为成员")
    row = ProjectMember(project_id=project.id, user_id=member_user.id, role=role, created_at=utcnow())
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        raise AppError(409, "CONFLICT", "该用户已是项目成员") from exc
    return row


def list_members(db: Session, user: User, project_id: uuid.UUID) -> dict[str, Any]:
    project = get_owned_project(db, user, project_id)
    owner = db.get(User, project.owner_id)
    rows = list(
        db.scalars(select(ProjectMember).where(ProjectMember.project_id == project.id).order_by(ProjectMember.created_at)).all()
    )
    items = []
    for row in rows:
        member = db.get(User, row.user_id)
        items.append(
            {
                "id": str(row.id),
                "userId": str(row.user_id),
                "username": member.username if member else "",
                "displayName": member.display_name if member else "",
                "role": row.role,
            }
        )
    return {
        "owner": {
            "userId": str(project.owner_id),
            "username": owner.username if owner else "",
            "displayName": owner.display_name if owner else "",
            "role": "owner",
        },
        "items": items,
    }


def update_member_role(db: Session, user: User, project_id: uuid.UUID, member_id: uuid.UUID, role: str) -> ProjectMember:
    get_owned_project(db, user, project_id)
    if role not in {"tester", "readonly"}:
        raise AppError(422, "VALIDATION_ERROR", "角色只能是 tester 或 readonly")
    row = db.get(ProjectMember, member_id)
    if row is None or row.project_id != project_id:
        raise AppError(404, "NOT_FOUND", "成员不存在")
    row.role = role
    return row


def remove_member(db: Session, user: User, project_id: uuid.UUID, member_id: uuid.UUID) -> None:
    get_owned_project(db, user, project_id)
    row = db.get(ProjectMember, member_id)
    if row is None or row.project_id != project_id:
        raise AppError(404, "NOT_FOUND", "成员不存在")
    db.delete(row)


def batch_review(
    db: Session,
    user: User,
    project_id: uuid.UUID,
    *,
    action: str,
    version_ids: list[uuid.UUID],
    reason: str | None,
    ip: str | None,
) -> int:
    from app.modules.testing.service import approve_version, reject_version, submit_review

    get_owned_project(db, user, project_id)
    if action not in {"submit_and_approve", "approve", "reject"} or not version_ids:
        raise AppError(422, "VALIDATION_ERROR", "请选择用例和有效的批量审核操作")

    versions = {
        version.id: version
        for version in db.scalars(
            select(TestCaseVersion)
            .join(TestCase, TestCaseVersion.case_id == TestCase.id)
            .where(TestCase.project_id == project_id, TestCaseVersion.id.in_(version_ids))
            .order_by(TestCaseVersion.id)
            .with_for_update(of=TestCaseVersion)
        )
    }
    if versions.keys() != set(version_ids):
        raise AppError(404, "NOT_FOUND", "部分用例不存在或不属于当前项目")

    try:
        with db.begin_nested():
            for version_id in dict.fromkeys(version_ids):
                version = versions[version_id]
                name = version.name
                if action == "submit_and_approve":
                    if version.review_status != "draft":
                        raise AppError(409, "CONFLICT", "只有草稿用例可以提交并通过")
                    submit_review(db, user, version_id, ip)
                if action == "reject":
                    reject_version(db, user, version_id, reason or "", ip)
                else:
                    approve_version(db, user, version_id, ip)
    except AppError as error:
        details = error.details if isinstance(error.details, dict) else {}
        if "decision" in details and "stage" in details:
            write_audit(
                db,
                action="pytest.baseline_check",
                actor_id=user.id,
                resource_type="pytest_draft",
                detail={key: details[key] for key in ("decision", "codes", "stage")},
                ip=ip,
            )
            db.commit()
        raise AppError(
            error.status_code,
            error.code,
            f"「{name}」：{error.message}。本批次未更新用例。",
            {**details, "versionId": str(version_id)},
        ) from error
    return len(versions)


def _inbox(user: User):
    owned = select(Project.id).where(Project.owner_id == user.id)
    return select(Notification).where(
        Notification.user_id == user.id,
        or_(Notification.project_id.is_(None), Notification.project_id.in_(owned)),
        or_(Notification.deliver_at.is_(None), Notification.deliver_at <= utcnow()),
    )


def list_notifications(db: Session, user: User) -> tuple[list[Notification], int]:
    inbox = _inbox(user)
    unread = inbox.where(Notification.read_at.is_(None)).with_only_columns(func.count(Notification.id))
    recent = inbox.order_by(func.coalesce(Notification.deliver_at, Notification.created_at).desc()).limit(50)
    return list(db.scalars(recent)), db.scalar(unread) or 0


def notification_payload(item: Notification) -> dict[str, Any]:
    prefix = f"共 {item.event_count} 条，最新：" if item.event_count > 1 else ""
    return {
        "id": str(item.id),
        "title": item.title,
        "body": prefix + item.body,
        "projectId": str(item.project_id) if item.project_id else None,
        "targetId": str(item.target_id) if item.target_id else None,
        "kind": item.kind,
        "eventCount": item.event_count,
        "readAt": item.read_at.isoformat() if item.read_at else None,
        "createdAt": item.created_at.isoformat(),
    }


def mark_notification_read(db: Session, user: User, notification_id: uuid.UUID) -> Notification:
    item = db.scalar(_inbox(user).where(Notification.id == notification_id).with_for_update())
    if item is None:
        raise AppError(404, "NOT_FOUND", "通知不存在")
    if item.target_id:
        target = db.get(DefectCandidate if item.kind == "high" else TestRun, item.target_id)
        if target is None or target.project_id != item.project_id:
            raise AppError(404, "NOT_FOUND", "通知目标不存在")
        get_owned_project(db, user, target.project_id)
    if item.read_at is None:
        item.read_at = utcnow()
    return item


def mark_all_notifications_read(db: Session, user: User) -> int:
    rows = list(db.scalars(_inbox(user).where(Notification.read_at.is_(None))))
    now = utcnow()
    for item in rows:
        item.read_at = now
    return len(rows)


def _quiet_until(now: datetime, hours: dict[str, str] | None) -> datetime | None:
    if not hours:
        return None
    local = now.astimezone(timezone(timedelta(hours=8)))
    start, end = time.fromisoformat(hours["start"]), time.fromisoformat(hours["end"])
    clock = local.time()
    if start < end and not start <= clock < end:
        return None
    if start > end and end <= clock < start:
        return None
    day = local.date() + timedelta(days=int(clock >= end))
    return datetime.combine(day, end, tzinfo=local.tzinfo).astimezone(timezone.utc)


def notify(db: Session, user_id: uuid.UUID | None, project_id: uuid.UUID,
           kind: str, target_id: uuid.UUID, body: str) -> None:
    if user_id is None:
        return
    # 同一收件人的并发写入串行处理，首次通知也不会重复建组。
    user = db.get(User, user_id, with_for_update=True)
    if user is None:
        return
    now = utcnow()
    title = {"completed": "执行完成", "error": "执行异常", "high": "高危缺陷提醒"}[kind]
    until = None if kind == "high" else _quiet_until(now, user.quiet_hours)
    if kind != "high":
        window = (Notification.deliver_at == until) if until else (
            Notification.deliver_at.is_(None) & (Notification.created_at > now - timedelta(seconds=30))
        )
        previous = db.scalar(select(Notification).where(
            Notification.user_id == user_id, Notification.project_id == project_id,
            Notification.kind == kind, Notification.read_at.is_(None), window,
        ).order_by(Notification.created_at.desc()).limit(1).with_for_update())
        if previous:
            previous.event_count += 1
            previous.body, previous.target_id = body, target_id
            return
    db.add(Notification(user_id=user_id, project_id=project_id, kind=kind, title=title,
                        target_id=target_id, body=body, created_at=now, deliver_at=until))
    db.flush()


def record_defect_candidates(db: Session, run: TestRun) -> int:
    results = list(db.scalars(select(RunResult).where(RunResult.run_id == run.id, RunResult.status == "assertion_failed")).all())
    created = 0
    for result in results:
        db.add(
            DefectCandidate(
                project_id=run.project_id,
                run_id=run.id,
                title="断言失败候选",
                status="candidate",
                detail={
                    "note": "这是失败候选，不是已确认漏洞。",
                    "responseStatus": result.response_status,
                    "errorClass": result.error_class,
                    "errorMessage": result.error_message,
                },
                created_at=utcnow(),
            )
        )
        created += 1
    return created


DEFECT_STATUSES = {"candidate", "watching", "dismissed"}


def defect_payload(item: DefectCandidate) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "projectId": str(item.project_id),
        "runId": str(item.run_id) if item.run_id else None,
        "title": item.title,
        "status": item.status,
        "detail": item.detail,
        "createdAt": item.created_at.isoformat(),
        "label": "候选缺陷，不是已确认缺陷或漏洞",
    }


def list_defects(db: Session, user: User, project_id: uuid.UUID) -> list[DefectCandidate]:
    get_owned_project(db, user, project_id)
    return list(
        db.scalars(select(DefectCandidate).where(DefectCandidate.project_id == project_id).order_by(DefectCandidate.created_at.desc())).all()
    )


def get_defect(db: Session, user: User, defect_id: uuid.UUID) -> DefectCandidate:
    item = db.get(DefectCandidate, defect_id)
    if item is None:
        raise AppError(404, "NOT_FOUND", "候选缺陷不存在")
    get_owned_project(db, user, item.project_id)
    return item


def flag_high_risk(db: Session, user: User, defect_id: uuid.UUID) -> DefectCandidate:
    item = get_defect(db, user, defect_id)
    db.refresh(item, with_for_update=True)
    if item.status == "dismissed":
        raise AppError(409, "CONFLICT", "已排除的候选不能标为高危")
    if item.detail.get("severity") != "high":
        item.detail = {**item.detail, "severity": "high"}
        notify(db, user.id, item.project_id, "high", item.id, f"高危候选待复核：{item.title}")
    return item


def update_defect_status(db: Session, user: User, defect_id: uuid.UUID, status: str) -> DefectCandidate:
    if status not in DEFECT_STATUSES:
        raise AppError(422, "VALIDATION_ERROR", "候选缺陷不能标成已确认缺陷。可选状态：候选、继续观察、已排除")
    item = get_defect(db, user, defect_id)
    item.status = status
    return item


def save_schedule(db: Session, user: User, suite_id: uuid.UUID, cron: str) -> Schedule:
    suite = db.get(Suite, suite_id)
    if suite is None:
        raise AppError(404, "NOT_FOUND", "用例集不存在")
    get_owned_project(db, user, suite.project_id)
    parts = cron.split()
    if len(parts) != 5:
        raise AppError(422, "VALIDATION_ERROR", "cron 需要 5 段")
    row = Schedule(suite_id=suite.id, cron=cron, enabled=True, next_run_at=utcnow(), created_at=utcnow())
    db.add(row)
    db.flush()
    _schedule_event(db, row.id, "created", f"已保存 cron：{cron}")
    return row


def _schedule_event(db: Session, schedule_id: uuid.UUID, kind: str, message: str, run_id: uuid.UUID | None = None) -> None:
    db.add(ScheduleEvent(schedule_id=schedule_id, kind=kind, message=message, run_id=run_id, created_at=utcnow()))


def list_schedules(db: Session, user: User, project_id: uuid.UUID) -> list[dict[str, Any]]:
    get_owned_project(db, user, project_id)
    suites = list(db.scalars(select(Suite).where(Suite.project_id == project_id)).all())
    by_id = {item.id: item for item in suites}
    if not by_id:
        return []
    rows = list(
        db.scalars(select(Schedule).where(Schedule.suite_id.in_(by_id)).order_by(Schedule.created_at.desc())).all()
    )
    payload = []
    for row in rows:
        suite = by_id[row.suite_id]
        payload.append(
            {
                "id": str(row.id),
                "suiteId": str(row.suite_id),
                "suiteName": suite.name,
                "isRegression": suite.is_regression,
                "cron": row.cron,
                "enabled": row.enabled,
                "nextRunAt": row.next_run_at.isoformat() if row.next_run_at else None,
                "createdAt": row.created_at.isoformat(),
            }
        )
    return payload


def update_schedule(
    db: Session,
    user: User,
    schedule_id: uuid.UUID,
    *,
    cron: str | None,
    enabled: bool | None,
) -> Schedule:
    row = db.get(Schedule, schedule_id)
    if row is None:
        raise AppError(404, "NOT_FOUND", "计划不存在")
    suite = db.get(Suite, row.suite_id)
    if suite is None:
        raise AppError(404, "NOT_FOUND", "用例集不存在")
    get_owned_project(db, user, suite.project_id)
    if cron is not None:
        parts = cron.split()
        if len(parts) != 5:
            raise AppError(422, "VALIDATION_ERROR", "cron 需要 5 段")
        row.cron = cron
        _schedule_event(db, row.id, "updated", f"已修改 cron：{cron}")
    if enabled is not None and enabled != row.enabled:
        row.enabled = enabled
        _schedule_event(db, row.id, "enabled" if enabled else "disabled", "已启用" if enabled else "已停用")
    return row


def list_schedule_events(db: Session, user: User, schedule_id: uuid.UUID) -> list[dict[str, Any]]:
    row = db.get(Schedule, schedule_id)
    if row is None:
        raise AppError(404, "NOT_FOUND", "计划不存在")
    suite = db.get(Suite, row.suite_id)
    if suite is None:
        raise AppError(404, "NOT_FOUND", "用例集不存在")
    get_owned_project(db, user, suite.project_id)
    events = list(
        db.scalars(select(ScheduleEvent).where(ScheduleEvent.schedule_id == row.id).order_by(ScheduleEvent.created_at.desc())).all()
    )
    return [
        {
            "id": str(item.id),
            "kind": item.kind,
            "message": item.message,
            "runId": str(item.run_id) if item.run_id else None,
            "createdAt": item.created_at.isoformat(),
        }
        for item in events
    ]


def dispatch_due_schedules(db: Session, user: User) -> int:
    """只处理已经到期的记录。这里不声称系统 cron 已在后台持续运行。"""

    due = list(
        db.scalars(select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at.is_not(None), Schedule.next_run_at <= utcnow())).all()
    )
    count = 0
    for item in due:
        suite = db.get(Suite, item.suite_id)
        if suite is None:
            continue
        try:
            versions = suite_versions(db, suite)
            run = prepare_run(
                db,
                user,
                suite.project_id,
                confirm_writes=False,
                ip=None,
                versions=versions,
                suite_id=suite.id,
                idempotency_key=None,
            )
            count += 1
            _schedule_event(db, item.id, "dispatched", "已入队一次执行", run.id)
        except AppError as exc:
            _schedule_event(db, item.id, "skipped", exc.message)
        item.next_run_at = None
    return count


def dependency_demo(db: Session, user: User, project_id: uuid.UUID) -> dict[str, str]:
    project = get_owned_project(db, user, project_id)
    # 依赖链示例的请求内容写死为 /api/products，endpoint 必须显式匹配同一路径，
    # 否则契约里有多个 POST 接口时会挂到错误接口上（影响 spec_version 关联）。
    endpoint = db.scalar(
        select(ApiEndpoint).where(
            ApiEndpoint.project_id == project.id,
            ApiEndpoint.method == "POST",
            ApiEndpoint.path == "/api/products",
        )
    )
    detail = db.scalar(
        select(ApiEndpoint).where(ApiEndpoint.project_id == project.id, ApiEndpoint.path == "/api/products/{id}")
    )
    if endpoint is None or detail is None:
        raise AppError(422, "VALIDATION_ERROR", "请先载入包含创建和详情接口的契约")
    first_case = TestCase(project_id=project.id, endpoint_id=endpoint.id, created_at=utcnow())
    second_case = TestCase(project_id=project.id, endpoint_id=detail.id, created_at=utcnow())
    db.add(first_case)
    db.add(second_case)
    db.flush()
    first = TestCaseVersion(
        case_id=first_case.id,
        version_number=1,
        spec_version=endpoint.spec_version,
        name="创建商品并提取编号",
        description="从响应提取 productId，供后续用例使用。",
        scenario="依赖链",
        basis="契约声明创建成功返回 201，响应含 id。",
        method="POST",
        relative_path="/api/products",
        headers={},
        query={},
        path_params={},
        body={"name": "依赖商品", "price": 10.5},
        timeout_seconds=30,
        assertions=[{"type": "statusCode", "expected": 201}],
        extract=[{"name": "productId", "path": "id"}],
        dependencies=[],
        review_status="confirmed",
        enabled=True,
        origin="manual",
        created_by=user.id,
        created_at=utcnow(),
    )
    second = TestCaseVersion(
        case_id=second_case.id,
        version_number=1,
        spec_version=detail.spec_version,
        name="用提取的编号查询商品",
        description="路径使用 {{productId}}。",
        scenario="依赖链",
        basis="前置步骤提取 productId。本用例不写死演示服务里的缺陷。",
        method="GET",
        relative_path="/api/products/{{productId}}",
        headers={},
        query={},
        path_params={},
        body=None,
        timeout_seconds=30,
        assertions=[{"type": "statusCode", "expected": 200}],
        extract=[],
        dependencies=[str(first_case.id)],
        review_status="confirmed",
        enabled=True,
        origin="manual",
        created_by=user.id,
        created_at=utcnow(),
    )
    db.add(first)
    db.add(second)
    db.flush()
    suite = create_suite(
        db,
        user,
        project.id,
        name="依赖链示例",
        case_ids=[first_case.id, second_case.id],
        is_regression=False,
    )
    return {"suiteId": str(suite.id), "firstCaseId": str(first_case.id), "secondCaseId": str(second_case.id)}


def recover_stale_runs(db: Session) -> int:
    from app.modules.testing.service import _write_report

    now = utcnow()
    stale = list(
        db.scalars(select(TestRun).where(TestRun.status == "running", TestRun.lease_expires_at.is_not(None), TestRun.lease_expires_at < now)).all()
    )
    recovered = 0
    for run in stale:
        saved = {
            str(item.case_version_id)
            for item in db.scalars(select(RunResult).where(RunResult.run_id == run.id)).all()
        }
        remaining = [item for item in run.snapshot.get("caseVersionIds", []) if item not in saved]
        unknown = False
        if remaining:
            version = db.get(TestCaseVersion, uuid.UUID(str(remaining[0])))
            if version is not None and version.method in WRITE_METHODS:
                db.add(
                    RunResult(
                        run_id=run.id,
                        case_version_id=version.id,
                        ordinal=len(saved) + 1,
                        status="execution_error",
                        request={"method": version.method, "url": version.relative_path},
                        response_status=None,
                        response_body=None,
                        error_class="unknown",
                        error_message="写请求结果未知，禁止自动重放",
                        assertion_results=[],
                        attempt_count=1,
                        created_at=now,
                    )
                )
                run.execution_error_count += 1
                remaining = remaining[1:]
                unknown = True
        snapshot = dict(run.snapshot)
        snapshot["caseVersionIds"] = remaining
        run.snapshot = snapshot
        run.worker_id = None
        run.lease_expires_at = None
        if remaining:
            run.status = "queued"
        else:
            run.status = "failed" if unknown else "succeeded"
            run.abort_reason = "Worker 失联后已恢复。未知结果的写请求没有重放。" if unknown else None
            run.finished_at = now
            _write_report(db, run)
        recovered += 1
    return recovered


def _reject_archived(project: Project) -> None:
    if project.status == "archived":
        raise AppError(409, "ARCHIVED", "归档项目不能执行")


def _reject_readonly(db: Session, user: User, project: Project) -> None:
    if project.owner_id == user.id:
        return
    member = db.scalar(
        select(ProjectMember).where(ProjectMember.project_id == project.id, ProjectMember.user_id == user.id)
    )
    if member is not None and member.role == "readonly":
        raise AppError(403, "FORBIDDEN", "只读成员不能执行")


def _request_hash(project_id: uuid.UUID, suite_id: uuid.UUID | None, confirm_writes: bool, version_ids: list[str]) -> str:
    raw = "|".join(
        [
            str(project_id),
            str(suite_id or ""),
            "1" if confirm_writes else "0",
            ",".join(sorted(version_ids)),
        ]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _idempotent_run(db: Session, user: User, key: str, digest: str) -> TestRun | None:
    record = db.scalar(
        select(IdempotencyRecord).where(IdempotencyRecord.user_id == user.id, IdempotencyRecord.idem_key == key[:200])
    )
    if record is None or record.expires_at <= utcnow():
        return None
    if record.request_hash != digest:
        raise AppError(409, "IDEMPOTENCY_CONFLICT", "同一个 Idempotency-Key 对应了不同参数")
    run = db.get(TestRun, record.run_id)
    if run is None:
        return None
    return run
