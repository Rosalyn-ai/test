"""US-06.1：项目 ZIP 快照上传与查询。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import client_ip, get_current_user, get_db
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.responses import success
from app.models.snapshot import ProjectSnapshot
from app.models.user import User
from app.modules.audit.service import write_audit
from app.modules.projects.service import get_owned_project
from app.modules.snapshot import create_snapshot, snapshot_detail, snapshot_payload
from app.modules.snapshot.security import MAX_ARCHIVE_BYTES

router = APIRouter()

# 多读 1 字节用于判定超限
_READ_LIMIT = MAX_ARCHIVE_BYTES + 1


@router.post("/projects/{project_id}/snapshots", status_code=201)
async def upload_snapshot(
    project_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    project = get_owned_project(db, user, project_id)
    name = (file.filename or "snapshot.zip").strip() or "snapshot.zip"
    if len(name) > 255:
        name = name[-255:]

    payload = await file.read(_READ_LIMIT)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise AppError(413, "ARCHIVE_TOO_LARGE", "归档文件不能超过 20 MiB")

    snapshot = create_snapshot(
        db,
        project_id=project.id,
        owner_id=user.id,
        original_name=name,
        payload=payload,
    )
    write_audit(
        db,
        action="snapshot.create",
        actor_id=user.id,
        resource_type="snapshot",
        resource_id=str(snapshot.id),
        detail={"projectId": str(project.id), "digest": snapshot.digest, "fileCount": snapshot.file_count},
        ip=client_ip(request, settings),
    )
    return success(snapshot_detail(snapshot), "快照已创建")


@router.get("/projects/{project_id}/snapshots")
def list_snapshots(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    get_owned_project(db, user, project_id)
    rows = db.scalars(
        select(ProjectSnapshot)
        .where(ProjectSnapshot.project_id == project_id)
        .order_by(ProjectSnapshot.created_at.desc())
    ).all()
    return success({"items": [snapshot_payload(item) for item in rows], "total": len(rows)})


@router.get("/projects/{project_id}/snapshots/{snapshot_id}")
def get_snapshot(
    project_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    get_owned_project(db, user, project_id)
    snapshot = db.get(ProjectSnapshot, snapshot_id)
    if snapshot is None or snapshot.project_id != project_id:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    return success(snapshot_detail(snapshot))
