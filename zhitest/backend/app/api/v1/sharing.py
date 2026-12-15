"""US-09.4 报告只读分享链接接口。"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.errors import AppError
from app.core.responses import success
from app.models.testing import DataReport
from app.models.user import User
from app.modules.report_export import render_shared_html
from app.modules.sharing import create_share_token, require_share_secret, verify_share_token
from app.modules.testing.service import report_for_run, report_payload

router = APIRouter()


class ShareBody(BaseModel):
    ttlSeconds: int = Field(default=7 * 24 * 3600, ge=60, le=30 * 24 * 3600)


@router.post("/runs/{run_id}/report/share")
def create_report_share(
    run_id: uuid.UUID,
    body: ShareBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """生成只读分享链接（需登录；链接本身免登录可访问）。"""
    report_for_run(db, user, run_id)  # 鉴权：只有能查看该报告的人才能生成分享
    require_share_secret()  # 生产缺部署密钥时返回 503，不签发用兜底常量签名的链接
    token, expires_at = create_share_token(str(run_id), ttl_seconds=body.ttlSeconds)
    return success(
        {
            "token": token,
            "url": f"/api/v1/shared/report/{token}",
            "expiresAt": expires_at,
            "runId": str(run_id),
        },
        "只读链接已生成",
    )


@router.get("/shared/report/{token}")
def read_shared_report(token: str, db: Session = Depends(get_db)) -> Response:
    """免登录读取只读报告（由 HMAC 签名令牌授权）。"""
    try:
        run_id = verify_share_token(token)
    except ValueError as exc:
        raise AppError(403, "SHARE_LINK_INVALID", str(exc)) from exc
    report = db.scalar(select(DataReport).where(DataReport.run_id == uuid.UUID(run_id)))
    if report is None:
        raise AppError(404, "NOT_FOUND", "报告不存在或已删除")
    return HTMLResponse(render_shared_html(report_payload(report)))
