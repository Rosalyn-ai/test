"""US-06.2 可测目标树接口。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.responses import success
from app.models.user import User
from app.modules.analysis.service import build_target_tree, get_target_tree

router = APIRouter()


class TargetTreeBody(BaseModel):
    repoUrl: str = Field(min_length=1, max_length=500)
    ref: str | None = Field(default=None, max_length=200)


@router.post("/projects/{project_id}/target-tree")
def build(
    project_id: uuid.UUID,
    body: TargetTreeBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    payload = build_target_tree(db, user, project_id, body.repoUrl, body.ref or "")
    return success(payload, "可测目标树已生成")


@router.get("/projects/{project_id}/target-tree")
def detail(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success(get_target_tree(db, user, project_id))
