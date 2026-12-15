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
from app.modules.system_settings.service import get_all, reset_all, settings_load_status, update_values

router = APIRouter()


class UpdatePayload(BaseModel):
    changes: dict[str, Any]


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
    return success({"items": get_all(db), "overview": _overview(db, admin, settings)})


@router.put("")
def save_settings(
    payload: UpdatePayload,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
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
    return success({"items": items, "overview": _overview(db, admin, settings)}, "配置已保存并生效")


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
    return success({"items": items, "overview": _overview(db, admin, settings)}, "已恢复默认配置")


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
