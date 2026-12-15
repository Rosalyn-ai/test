"""US-06.2 可测目标树接口。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.responses import success
from app.models.user import User
from app.modules.analysis.service import build_snapshot_tree, build_target_tree, get_target_tree
from app.modules.testing.service import version_payload
from app.modules.testing.source_cases import create_source_case, queue_source_run

router = APIRouter()


class SourceCaseBody(BaseModel):
    targetId: str = Field(min_length=1, max_length=1000)
    args: list = Field(default_factory=list, max_length=100)
    expected: object


@router.post("/projects/{project_id}/source-cases", status_code=201)
def draft(
    project_id: uuid.UUID,
    body: SourceCaseBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    version = create_source_case(db, user, project_id, body.targetId, body.args, body.expected)
    return success(version_payload(db, version), "pytest 草稿已生成")


@router.post("/source-cases/{version_id}/runs", status_code=202)
def run_source_case(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    run = queue_source_run(db, user, version_id)
    return success({"id": str(run.id)}, "源码测试已入队")


class TargetTreeBody(BaseModel):
    repoUrl: str | None = Field(default=None, min_length=1, max_length=500)
    snapshotId: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    ref: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.repoUrl) == bool(self.snapshotId):
            raise ValueError("仓库地址和源码快照必须二选一")
        if self.snapshotId and self.ref:
            raise ValueError("源码快照无需指定 Git 引用")
        return self


@router.post("/projects/{project_id}/target-tree")
def build(
    project_id: uuid.UUID,
    body: TargetTreeBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    if body.snapshotId:
        payload = build_snapshot_tree(db, user, project_id, body.snapshotId)
    else:
        payload = build_target_tree(db, user, project_id, body.repoUrl or "", body.ref or "")
    return success(payload, "可测目标树已生成")


@router.get("/projects/{project_id}/target-tree")
def detail(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    return success(get_target_tree(db, user, project_id))
