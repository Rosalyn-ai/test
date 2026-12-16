import uuid

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.deps import client_ip, get_current_user, get_db
from app.core.config import Settings, get_settings
from app.core.responses import success
from app.models.user import User
from app.modules.projects.service import (
    archive_project,
    create_project,
    delete_project,
    get_owned_project,
    list_projects,
    project_payload,
    restore_project,
    validate_base_url,
)

router = APIRouter()


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    base_url: str = Field(alias="baseUrl", min_length=1, max_length=500)
    env_label: str = Field(alias="envLabel", min_length=1, max_length=32)

    model_config = {"populate_by_name": True}

    @field_validator("name", "env_label")
    @classmethod
    def strip_required(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("不能为空")
        return text

    @field_validator("description")
    @classmethod
    def strip_description(cls, value: str) -> str:
        return value.strip()

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, value: str) -> str:
        return validate_base_url(value)


@router.post("", status_code=201)
def create(
    body: ProjectCreate,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    project = create_project(
        db,
        user,
        name=body.name,
        description=body.description,
        base_url=body.base_url,
        env_label=body.env_label,
        ip=client_ip(request, settings),
    )
    return success(project_payload(project, db), "创建成功")


@router.get("")
def list_my_projects(
    q: str | None = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    rows, total = list_projects(db, user, q=q.strip() if q else None, page=page, page_size=page_size)
    return success(
        {
            "items": [project_payload(item, db) for item in rows],
            "page": page,
            "pageSize": page_size,
            "total": total,
        }
    )


@router.get("/{project_id}")
def detail(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    project = get_owned_project(db, user, project_id)
    return success(project_payload(project, db))


# ── US-01.3：归档 / 恢复 / 软删除生命周期（AC-24）─────────────────────────


@router.post("/{project_id}/archive")
def archive(
    project_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """归档项目：禁止新生成/审核修改/执行，活动任务继续到终态。"""
    project = archive_project(db, user, project_id, ip=client_ip(request, settings))
    return success(project_payload(project, db), "已归档，进行中的任务会继续到终态")


@router.post("/{project_id}/restore")
def restore(
    project_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """恢复已归档项目，重新允许写入与执行。"""
    project = restore_project(db, user, project_id, ip=client_ip(request, settings))
    return success(project_payload(project, db), "已恢复")


@router.delete("/{project_id}")
def remove(
    project_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """软删除项目；有活动任务则 409 拒绝，运行证据不静默级联删除。"""
    project = delete_project(db, user, project_id, ip=client_ip(request, settings))
    return success(project_payload(project, db), "已删除，可联系管理员在保留期内恢复")
