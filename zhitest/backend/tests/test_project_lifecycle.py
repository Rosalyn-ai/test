"""US-01.3 项目归档/删除生命周期（AC-24）。

验收口径（需求 V1.3 第 7 章）：
- 归档后禁止新生成、审核修改和执行；活动任务继续到终态，不自动取消
- 删除首版采用软删除；有活动任务时拒绝删除
- 运行证据不静默级联删除，按保留期策略清理
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.project import Project
from app.models.testing import GenerationTask, RunArtifact, TestRun as RunRecord
from app.models.user import User
from tests.helpers import login


def _create(client: TestClient, name: str = "生命周期项目") -> str:
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "description": "", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _make_run(db: Session, project_id: str, status: str) -> RunRecord:
    run = RunRecord(
        id=uuid.uuid4(),
        project_id=uuid.UUID(project_id),
        status=status,
        snapshot={"cases": []},
        created_at=datetime.now(timezone.utc),
    )
    db.add(run)
    db.commit()
    return run


def _audit_count(db: Session, action: str) -> int:
    return db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == action)) or 0


def test_archive_blocks_writes_but_keeps_active_tasks(client: TestClient, db_session: Session) -> None:
    login(client)
    pid = _create(client)
    run = _make_run(db_session, pid, "running")

    archived = client.post(f"/api/v1/projects/{pid}/archive")
    assert archived.status_code == 200, archived.text
    body = archived.json()["data"]
    assert body["status"] == "archived"
    assert body["activeTasks"]["runs"] == 1

    # 归档后不能再创建执行任务
    blocked = client.post(f"/api/v1/projects/{pid}/runs", json={"confirmWrites": True})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "ARCHIVED"

    # 活动任务未被自动取消，状态保持
    db_session.expire_all()
    assert db_session.get(RunRecord, run.id).status == "running"

    restored = client.post(f"/api/v1/projects/{pid}/restore")
    assert restored.status_code == 200
    assert restored.json()["data"]["status"] == "active"
    assert _audit_count(db_session, "project.archive") == 1
    assert _audit_count(db_session, "project.restore") == 1


def test_delete_rejected_when_active_runs_or_generation(client: TestClient, db_session: Session) -> None:
    login(client)
    pid = _create(client)
    _make_run(db_session, pid, "queued")

    denied = client.delete(f"/api/v1/projects/{pid}")
    assert denied.status_code == 409
    assert denied.json()["code"] == "ACTIVE_TASKS"
    assert "1 个运行" in denied.json()["message"]

    db_session.expire_all()
    stored = db_session.get(Project, uuid.UUID(pid))
    assert stored is not None and stored.deleted_at is None
    assert _audit_count(db_session, "project.delete") == 0

    # 活动生成任务同样拦截
    db_session.get(RunRecord, db_session.scalar(select(RunRecord.id))).status = "succeeded"
    db_session.add(
        GenerationTask(
            id=uuid.uuid4(),
            project_id=uuid.UUID(pid),
            status="running",
            created_by=db_session.scalar(select(User.id)),
        )
    )
    db_session.commit()
    denied2 = client.delete(f"/api/v1/projects/{pid}")
    assert denied2.status_code == 409
    assert "1 个生成任务" in denied2.json()["message"]


def test_soft_delete_hides_project_and_keeps_evidence(client: TestClient, db_session: Session) -> None:
    login(client)
    pid = _create(client)
    run = _make_run(db_session, pid, "succeeded")

    # 归档一个证据，确认删除项目不静默删证据行
    db_session.add(
        RunArtifact(
            id=uuid.uuid4(),
            run_id=run.id,
            kind="request",
            object_key="evidence/keep.json",
            expires_at=datetime.now(timezone.utc) + timedelta(days=180),
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    deleted = client.delete(f"/api/v1/projects/{pid}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deletedAt"] is not None

    # 列表与详情均不可见
    listed = client.get("/api/v1/projects")
    assert listed.json()["data"]["total"] == 0
    missing = client.get(f"/api/v1/projects/{pid}")
    assert missing.status_code == 404

    # 底层行与证据仍在（软删 + 保留期策略），没有被级联清理
    db_session.expire_all()
    stored = db_session.get(Project, uuid.UUID(pid))
    assert stored is not None and stored.deleted_at is not None
    assert db_session.scalar(select(func.count()).select_from(RunArtifact)) == 1
    assert _audit_count(db_session, "project.delete") == 1


def test_soft_deleted_name_can_be_reused(client: TestClient, db_session: Session) -> None:
    """软删行仍占 (owner_id, name) 唯一约束；删除应释放原名，允许重建同名项目。"""
    login(client)
    pid = _create(client, "同名项目")
    assert client.delete(f"/api/v1/projects/{pid}").status_code == 200

    recreated = client.post(
        "/api/v1/projects",
        json={"name": "同名项目", "description": "", "baseUrl": "http://127.0.0.1:9001", "envLabel": "测试"},
    )
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["data"]["id"] != pid
    assert client.get("/api/v1/projects").json()["data"]["total"] == 1


def test_cross_owner_and_missing_project_are_not_found(client: TestClient) -> None:
    login(client)
    missing = uuid.uuid4()
    for method in ("post", "delete"):
        suffix = "/archive" if method == "post" else ""
        response = getattr(client, method)(f"/api/v1/projects/{missing}{suffix}")
        assert response.status_code == 404
