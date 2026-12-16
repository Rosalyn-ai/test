"""系统配置 API（仅管理员）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import client_ip, get_db, require_admin
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.responses import success
from app.models.audit import AuditLog
from app.models.project import Project
from app.models.user import User
from app.modules.audit.service import write_audit
from app.modules.system_settings.limits import limits_status
from app.modules.system_settings.service import (
    enable_model_config,
    get_all,
    model_config_view,
    reset_all,
    save_model_draft,
    settings_load_status,
    update_values,
)

router = APIRouter()


class UpdatePayload(BaseModel):
    changes: dict[str, Any]
    # AC-23：显式声明 draft=true 时，模型配置按「未启用草稿」保存，允许值暂不合法。
    draft: bool = False


def _overview(db: Session, admin: User, settings: Settings) -> dict[str, Any]:
    user_count = db.scalar(select(func.count()).select_from(User)) or 0
    project_count = db.scalar(select(func.count()).select_from(Project)) or 0
    status = settings_load_status()
    return {
        "role": admin.role,
        "environment": settings.env,
        "appName": settings.app_name,
        "userCount": int(user_count),
        "projectCount": int(project_count),
        # 启动装载失败时管理员在配置页直接看到降级原因，而不是悄然回退默认值。
        "settingsStatus": status.as_dict() if status is not None else {"status": "unknown", "code": None, "overrides": 0},
    }


@router.get("")
def read_settings(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    return success(
        {
            "items": get_all(db),
            "overview": _overview(db, admin, settings),
            "modelConfig": model_config_view(db),
            "limits": limits_status(db, settings),
        }
    )


@router.get("/limits")
def read_model_limits(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """管理员查看限额用量、阈值告警与最近调用记录（不含密钥）。"""
    return success(limits_status(db, settings))


@router.post("/model-config/draft")
def save_draft(
    payload: UpdatePayload,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """AC-23：保存无效模型配置为草稿，不启用、不改变运行时、密钥只回掩码。"""
    try:
        view = save_model_draft(db, payload.changes, admin.id)
    except ValueError as exc:
        raise AppError(422, "VALIDATION_ERROR", str(exc)) from exc
    write_audit(
        db,
        action="settings.model_draft.save",
        actor_id=admin.id,
        resource_type="system_setting",
        resource_id="model_config",
        detail={"keys": sorted(payload.changes), "status": view["status"]},
        ip=client_ip(request, settings),
    )
    return success({"modelConfig": view}, "模型配置草稿已保存，未启用")


@router.post("/model-config/enable")
def enable_model(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """AC-23：仅校验通过的草稿可启用；失败给独立原因且不产生覆盖项。"""
    view = enable_model_config(db, admin.id)
    write_audit(
        db,
        action="settings.model_config.enable",
        actor_id=admin.id,
        resource_type="system_setting",
        resource_id="model_config",
        detail={"keys": ["llm.baseUrl", "llm.model"], "status": view["status"]},
        ip=client_ip(request, settings),
    )
    return success({"modelConfig": view, "items": get_all(db), "limits": limits_status(db)}, "模型配置已启用并立即生效")


@router.put("")
def save_settings(
    payload: UpdatePayload,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    if payload.draft:
        # 与 /model-config/draft 共用一条检查链路，便于页面按草稿方式提交模型分组。
        try:
            view = save_model_draft(db, payload.changes, admin.id)
        except ValueError as exc:
            raise AppError(422, "VALIDATION_ERROR", str(exc)) from exc
        write_audit(
            db,
            action="settings.model_draft.save",
            actor_id=admin.id,
            resource_type="system_setting",
            resource_id="model_config",
            detail={"keys": sorted(payload.changes), "status": view["status"]},
            ip=client_ip(request, settings),
        )
        return success(
            {"items": get_all(db), "overview": _overview(db, admin, settings), "modelConfig": view},
            "模型配置草稿已保存，未启用",
        )
    try:
        items, changed = update_values(db, payload.changes, admin.id)
    except ValueError as exc:
        raise AppError(422, "VALIDATION_ERROR", str(exc)) from exc
    # 只记录真正写入或删除的配置项：KEEP_SECRET 占位符不算变更，空变更不写审计。
    # resource_id 是 String(64)，多个 key 拼接会超长，完整列表放在 detail.keys。
    if changed:
        write_audit(
            db,
            action="settings.update",
            actor_id=admin.id,
            resource_type="system_setting",
            resource_id=changed[0] if len(changed) == 1 else "multiple",
            detail={"keys": changed},
            ip=client_ip(request, settings),
        )
    return success(
        {
            "items": items,
            "overview": _overview(db, admin, settings),
            "modelConfig": model_config_view(db),
            "limits": limits_status(db),
        },
        "配置已保存并生效",
    )


@router.post("/reset")
def reset_settings(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    items = reset_all(db, admin.id)
    write_audit(
        db,
        action="settings.reset",
        actor_id=admin.id,
        resource_type="system_setting",
        resource_id="all",
        detail={},
        ip=client_ip(request, settings),
    )
    return success(
        {
            "items": items,
            "overview": _overview(db, admin, settings),
            "modelConfig": model_config_view(db),
            "limits": limits_status(db),
        },
        "已恢复默认配置",
    )


@router.get("/audit")
def settings_audit(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.resource_type == "system_setting")
        .order_by(AuditLog.created_at.desc())
        .limit(20)
    ).all()
    items = [
        {
            "action": row.action,
            "keys": (row.detail or {}).get("keys", []),
            "createdAt": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
    return success({"items": items})
