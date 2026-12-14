"""US-08.4 执行证据接口：列举、下载、清理过期证据。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_admin
from app.core.responses import success
from app.models.user import User
from app.modules.artifacts.service import (
    list_run_artifacts,
    purge_expired_artifacts,
    read_run_artifact,
)

router = APIRouter()


class PurgeBody(BaseModel):
    dryRun: bool = False


@router.get("/runs/{run_id}/artifacts")
def artifacts(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success({"items": list_run_artifacts(db, user, run_id)})


@router.get("/artifacts/{artifact_id}/download")
def download(
    artifact_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    row, data = read_run_artifact(db, user, artifact_id)
    return Response(
        content=data,
        media_type=row.media_type,
        headers={"Content-Disposition": f'attachment; filename="{row.kind}-{row.id}.json"'},
    )


@router.post("/artifacts/purge")
def purge(
    body: PurgeBody | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, object]:
    """清理过期证据。dryRun=true 时只统计，不删文件也不改行。

    安全默认：不带请求体时按预演处理（只统计），必须显式传 `{"dryRun": false}`
    才会真正删除文件与数据，避免一次误调用把证据清空。
    """

    dry_run = True if body is None else bool(body.dryRun)
    result = purge_expired_artifacts(db, dry_run=dry_run)
    db.commit()
    return success(result, f"已清理 {result['deleted']} 份过期证据")
