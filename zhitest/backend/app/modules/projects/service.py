from __future__ import annotations

import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.project import Project
from app.models.user import User
from app.modules.audit.service import write_audit


def validate_base_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        raise ValueError("Base URL 必填")
    if len(raw) > 500 or any(ch in raw for ch in (" ", "\t", "\r", "\n")):
        raise ValueError("Base URL 格式非法")
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("Base URL 格式非法")
    if parts.username or parts.password:
        raise ValueError("Base URL 不能包含用户名或密码")
    return raw


def project_payload(project: Project, db: Session | None = None) -> dict[str, object]:
    endpoint_count = 0
    case_count = 0
    last_run: dict[str, object] | None = None
    if db is not None:
        from app.models.testing import ApiEndpoint, TestCase, TestRun
        from app.modules.testing.service import pass_rate

        endpoint_count = (
            db.scalar(select(func.count()).select_from(ApiEndpoint).where(
                ApiEndpoint.project_id == project.id, ApiEndpoint.disabled.is_(False)
            )) or 0
        )
        case_count = db.scalar(select(func.count()).select_from(TestCase).where(TestCase.project_id == project.id)) or 0
        last = db.scalar(
            select(TestRun).where(TestRun.project_id == project.id).order_by(TestRun.created_at.desc()).limit(1)
        )
        if last is not None:
            rate, text = pass_rate(last.passed_count, last.assertion_failed_count)
            last_run = {
                "id": str(last.id),
                "status": last.status,
                "finishedAt": last.finished_at.isoformat() if last.finished_at else None,
                "passRate": rate,
                "passRateText": text,
            }
    return {
        "id": str(project.id),
        "ownerId": str(project.owner_id),
        "name": project.name,
        "description": project.description,
        "baseUrl": project.base_url,
        "envLabel": project.env_label,
        "status": project.status,
        "deletedAt": project.deleted_at.isoformat() if project.deleted_at else None,
        "activeTasks": active_task_counts(db, project.id) if db is not None else {"runs": 0, "generationTasks": 0, "total": 0},
        "endpointCount": int(endpoint_count),
        "caseCount": int(case_count),
        "lastRun": last_run,
        "createdAt": project.created_at.isoformat(),
        "updatedAt": project.updated_at.isoformat(),
    }


def create_project(
    db: Session,
    user: User,
    *,
    name: str,
    description: str,
    base_url: str,
    env_label: str,
    ip: str | None,
) -> Project:
    now = datetime.now(timezone.utc)
    project = Project(
        owner_id=user.id,
        name=name,
        description=description,
        base_url=base_url,
        env_label=env_label,
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    try:
        db.flush()
    except IntegrityError as exc:
        raise AppError(409, "CONFLICT", "项目名称已存在") from exc
    write_audit(
        db,
        action="project.create",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={"name": project.name, "envLabel": project.env_label},
        ip=ip,
    )
    return project


def list_projects(
    db: Session,
    user: User,
    *,
    q: str | None,
    page: int,
    page_size: int,
) -> tuple[list[Project], int]:
    # US-01.3：软删除的项目不再出现在列表中，避免误把已删资产当成可操作对象。
    filters = [Project.owner_id == user.id, Project.deleted_at.is_(None)]
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(Project.name.ilike(f"%{escaped}%", escape="\\"))
    total = db.scalar(select(func.count()).select_from(Project).where(*filters)) or 0
    rows = db.scalars(
        select(Project)
        .where(*filters)
        .order_by(Project.updated_at.desc(), Project.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(rows), int(total)


def get_owned_project(db: Session, user: User, project_id: uuid.UUID, *, include_deleted: bool = False) -> Project:
    project = db.get(Project, project_id)
    if (
        project is None
        or project.owner_id != user.id
        or (not include_deleted and project.deleted_at is not None)
    ):
        raise AppError(404, "NOT_FOUND", "资源不存在")
    return project


def get_writable_project(db: Session, user: User, project_id: uuid.UUID) -> Project:
    """在写入资产或创建任务前重新检查状态，和归档操作串行化。"""
    project = get_owned_project(db, user, project_id)
    # 同一事务中站点导入可能已更新执行地址和扫描摘要，不能用整行刷新覆盖它们。
    db.refresh(project, attribute_names=["status"], with_for_update=True)
    if project.status == "archived":
        raise AppError(409, "ARCHIVED", "项目已归档，请恢复后再修改资产或生成用例")
    return project


# US-01.3：活动任务状态。删除必须拒绝；归档允许其继续跑到终态（需求第 7 章）。
_ACTIVE_RUN_STATUSES = ("queued", "running", "cancelling")
_ACTIVE_TASK_STATUSES = ("queued", "running")


def active_task_counts(db: Session, project_id: uuid.UUID) -> dict[str, int]:
    """统计项目下尚未收敛的运行与生成任务，供删除门禁与归档提示使用。"""
    from app.models.testing import GenerationTask, TestRun

    runs = db.scalar(
        select(func.count()).select_from(TestRun).where(
            TestRun.project_id == project_id, TestRun.status.in_(_ACTIVE_RUN_STATUSES)
        )
    ) or 0
    tasks = db.scalar(
        select(func.count()).select_from(GenerationTask).where(
            GenerationTask.project_id == project_id, GenerationTask.status.in_(_ACTIVE_TASK_STATUSES)
        )
    ) or 0
    return {"runs": int(runs), "generationTasks": int(tasks), "total": int(runs) + int(tasks)}


def archive_project(
    db: Session, user: User, project_id: uuid.UUID, *, ip: str | None = None
) -> Project:
    """归档项目：禁止新生成/审核修改/执行；已有活动任务继续到终态，不自动取消。"""
    project = get_owned_project(db, user, project_id)
    db.refresh(project, attribute_names=["status"], with_for_update=True)
    if project.deleted_at is not None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    if project.status == "archived":
        return project
    project.status = "archived"
    project.updated_at = datetime.now(timezone.utc)
    write_audit(
        db,
        action="project.archive",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={"activeTasks": active_task_counts(db, project.id)},
        ip=ip,
    )
    return project


def restore_project(
    db: Session, user: User, project_id: uuid.UUID, *, ip: str | None = None
) -> Project:
    """恢复归档项目为 active；软删除项目不可直接恢复。"""
    project = get_owned_project(db, user, project_id)
    db.refresh(project, attribute_names=["status"], with_for_update=True)
    if project.status == "active" and project.deleted_at is None:
        return project
    project.status = "active"
    project.updated_at = datetime.now(timezone.utc)
    write_audit(
        db,
        action="project.restore",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        ip=ip,
    )
    return project


def delete_project(
    db: Session, user: User, project_id: uuid.UUID, *, ip: str | None = None
) -> Project:
    """软删除项目。有活动任务时拒绝（AC-24），运行证据不静默级联删除，交由保留期策略清理。"""
    project = get_owned_project(db, user, project_id)
    db.refresh(project, attribute_names=["status"], with_for_update=True)
    counts = active_task_counts(db, project.id)
    if counts["total"] > 0:
        raise AppError(
            409,
            "ACTIVE_TASKS",
            f"项目仍有 {counts['runs']} 个运行、{counts['generationTasks']} 个生成任务未完成，请等待终态或显式取消后再删除",
        )
    now = datetime.now(timezone.utc)
    original_name = project.name
    # (owner_id, name) 是唯一约束，软删行仍占名额；改名释放原名，允许用户重建同名项目。
    suffix = f"（已删除 {now:%Y%m%d%H%M%S}-{str(project.id)[:8]}）"
    project.name = f"{original_name[: max(1, 100 - len(suffix))]}{suffix}"
    project.deleted_at = now
    project.updated_at = now
    write_audit(
        db,
        action="project.delete",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={"name": original_name, "mode": "soft", "evidencePolicy": "retention"},
        ip=ip,
    )
    return project
