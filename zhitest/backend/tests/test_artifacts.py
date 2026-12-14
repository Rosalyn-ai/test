"""US-08.4 证据归档与保留期清理。

归档根目录用临时目录（monkeypatch artifact_dir），不会污染仓库。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.execution.artifact_store import LocalArtifactStore, get_artifact_store
from app.execution.runner import execute_run
from app.models import testing as testing_models
from app.modules.artifacts.service import (
    EVIDENCE_KIND,
    archive_run,
    purge_expired_artifacts,
)
from app.modules.testing.service import process_generation_task
from tests.helpers import login

OK_BODY = json.dumps({"items": []})
RETENTION_DAYS = 180


@pytest.fixture
def artifact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把归档根目录指向临时目录，避免写到仓库里的 var/artifacts。"""

    settings = get_settings()
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path), raising=False)
    return tmp_path


def test_local_store_roundtrip(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put("runs/a/evidence.json", b'{"a": 1}')
    assert stored["key"] == "runs/a/evidence.json"
    assert stored["size"] == 8
    assert len(stored["sha256"]) == 64
    assert store.exists("runs/a/evidence.json") is True
    assert store.read("runs/a/evidence.json") == b'{"a": 1}'
    assert store.delete("runs/a/evidence.json") is True
    assert store.exists("runs/a/evidence.json") is False
    # 不存在时 delete 返回 False，read 抛 FileNotFoundError
    assert store.delete("runs/a/evidence.json") is False
    with pytest.raises(FileNotFoundError):
        store.read("runs/a/evidence.json")


def test_local_store_rejects_unsafe_keys(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    for key in ("../evil.json", "runs/../../evil.json", "/etc/passwd", "  ", "runs/./../../x"):
        with pytest.raises(ValueError) as exc:
            store.put(key, b"x")
        assert "非法的对象键" in str(exc.value)


def _project_with_confirmed_case(client: TestClient, db_session: Session) -> str:
    login(client)
    response = client.post(
        "/api/v1/projects",
        json={"name": "证据项目", "description": "", "baseUrl": "http://127.0.0.1:9000", "envLabel": "测试"},
    )
    assert response.status_code == 201, response.text
    project_id = response.json()["data"]["id"]
    client.post(f"/api/v1/projects/{project_id}/contract/demo")
    created = client.post(f"/api/v1/projects/{project_id}/generation-tasks")
    assert created.status_code == 202, created.text
    process_generation_task(db_session, uuid.UUID(created.json()["data"]["id"]))
    db_session.commit()
    cases = client.get(f"/api/v1/projects/{project_id}/cases").json()["data"]["items"]
    target = next(
        item for item in cases if item["method"] == "GET" and item["relativePath"] == "/api/products"
    )
    assert client.post(f"/api/v1/case-versions/{target['id']}/submit").status_code == 200
    assert client.post(f"/api/v1/case-versions/{target['id']}/approve").status_code == 200
    return project_id


def _execute(client: TestClient, db_session: Session) -> uuid.UUID:
    project_id = _project_with_confirmed_case(client, db_session)
    created = client.post(f"/api/v1/projects/{project_id}/runs", json={"confirmWrites": False})
    assert created.status_code == 202, created.text
    run_id = uuid.UUID(created.json()["data"]["id"])
    stored = db_session.get(testing_models.TestRun, run_id)
    assert stored is not None
    stored.status = "running"
    db_session.commit()
    execute_run(db_session, run_id, transport=lambda request: (200, OK_BODY, None, None))
    db_session.expire_all()
    return run_id


def test_execute_run_archives_evidence(client: TestClient, db_session: Session, artifact_dir: Path) -> None:
    run_id = _execute(client, db_session)
    rows = list(
        db_session.scalars(
            select(testing_models.RunArtifact).where(testing_models.RunArtifact.run_id == run_id)
        ).all()
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == EVIDENCE_KIND
    assert row.media_type == "application/json"
    assert row.storage == "local"
    assert row.deleted_at is None
    # 保留期默认 180 天
    assert row.expires_at - row.created_at == timedelta(days=RETENTION_DAYS)
    assert row.size_bytes > 0
    assert len(row.sha256) == 64
    path = artifact_dir / "runs" / str(run_id) / "evidence.json"
    assert path.is_file()
    evidence = json.loads(path.read_text(encoding="utf-8"))
    assert evidence["runId"] == str(run_id)
    assert evidence["status"] == "succeeded"
    assert evidence["counts"]["passedCount"] == 1
    assert len(evidence["results"]) == 1
    assert evidence["results"][0]["status"] == "passed"


def test_archive_run_is_idempotent(client: TestClient, db_session: Session, artifact_dir: Path) -> None:
    run_id = _execute(client, db_session)
    run = db_session.get(testing_models.TestRun, run_id)
    assert run is not None
    again = archive_run(db_session, run)
    db_session.commit()
    rows = list(
        db_session.scalars(
            select(testing_models.RunArtifact).where(testing_models.RunArtifact.run_id == run_id)
        ).all()
    )
    assert len(rows) == 1
    assert again.id == rows[0].id


def test_artifacts_api_list_and_download(
    client: TestClient, db_session: Session, artifact_dir: Path
) -> None:
    run_id = _execute(client, db_session)
    listed = client.get(f"/api/v1/runs/{run_id}/artifacts")
    assert listed.status_code == 200, listed.text
    items = listed.json()["data"]["items"]
    assert len(items) == 1
    item = items[0]
    assert item["runId"] == str(run_id)
    assert item["kind"] == EVIDENCE_KIND
    assert item["mediaType"] == "application/json"
    on_disk_bytes = (artifact_dir / "runs" / str(run_id) / "evidence.json").read_bytes()
    assert item["sha256"] == hashlib.sha256(on_disk_bytes).hexdigest()

    downloaded = client.get(f"/api/v1/artifacts/{item['id']}/download")
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == on_disk_bytes
    assert "attachment;" in downloaded.headers["content-disposition"]
    assert json.loads(downloaded.content)["results"][0]["status"] == "passed"


def _seed_artifact(
    db_session: Session,
    run_id: uuid.UUID,
    *,
    kind: str,
    expires_at: datetime,
    store: LocalArtifactStore,
) -> testing_models.RunArtifact:
    key = f"runs/{run_id}/{kind}.json"
    stored = store.put(key, json.dumps({"kind": kind}).encode("utf-8"))
    now = datetime.now(timezone.utc)
    row = testing_models.RunArtifact(
        run_id=run_id,
        kind=kind,
        media_type="application/json",
        storage="local",
        object_key=key,
        size_bytes=stored["size"],
        sha256=stored["sha256"],
        created_at=now - timedelta(days=RETENTION_DAYS + 1),
        expires_at=expires_at,
    )
    db_session.add(row)
    db_session.commit()
    return row


def test_purge_expired_artifacts_removes_only_expired(
    client: TestClient, db_session: Session, artifact_dir: Path
) -> None:
    run_id = _execute(client, db_session)
    store = get_artifact_store()
    assert isinstance(store, LocalArtifactStore)
    expired = _seed_artifact(
        db_session,
        run_id,
        kind="trace",
        expires_at=datetime.now(timezone.utc) - timedelta(days=1),
        store=store,
    )
    result = purge_expired_artifacts(db_session, store=store)
    db_session.commit()
    assert result["scanned"] == 1
    assert result["deleted"] == 1
    assert result["failed"] == 0
    assert result["errors"] == []

    db_session.expire_all()
    expired_row = db_session.get(testing_models.RunArtifact, expired.id)
    assert expired_row is not None
    assert expired_row.deleted_at is not None
    assert not (artifact_dir / "runs" / str(run_id) / "trace.json").exists()
    # 未过期的证据文件与行都不动
    evidence = db_session.scalar(
        select(testing_models.RunArtifact).where(
            testing_models.RunArtifact.run_id == run_id,
            testing_models.RunArtifact.kind == EVIDENCE_KIND,
        )
    )
    assert evidence is not None
    assert evidence.deleted_at is None
    assert (artifact_dir / "runs" / str(run_id) / "evidence.json").is_file()
    # 列表只返回未清理的证据
    items = client.get(f"/api/v1/runs/{run_id}/artifacts").json()["data"]["items"]
    assert [item["kind"] for item in items] == [EVIDENCE_KIND]


def test_purge_expired_artifacts_dry_run_changes_nothing(
    client: TestClient, db_session: Session, artifact_dir: Path
) -> None:
    run_id = _execute(client, db_session)
    store = get_artifact_store()
    expired = _seed_artifact(
        db_session,
        run_id,
        kind="dryrun",
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        store=store,
    )
    result = purge_expired_artifacts(db_session, store=store, dry_run=True)
    db_session.commit()
    assert result == {"scanned": 1, "deleted": 0, "failed": 0, "errors": []}
    db_session.expire_all()
    row = db_session.get(testing_models.RunArtifact, expired.id)
    assert row is not None
    assert row.deleted_at is None
    assert (artifact_dir / "runs" / str(run_id) / "dryrun.json").is_file()

    api_result = client.post("/api/v1/artifacts/purge", json={"dryRun": True})
    assert api_result.status_code == 200, api_result.text
    assert api_result.json()["data"]["deleted"] == 0
    assert (artifact_dir / "runs" / str(run_id) / "dryrun.json").is_file()

    # 真清理：管理员接口走 purge 后行被软删除、文件被删除
    real = client.post("/api/v1/artifacts/purge", json={"dryRun": False})
    assert real.status_code == 200, real.text
    assert real.json()["data"]["deleted"] == 1
    assert real.json()["message"] == "已清理 1 份过期证据"
    db_session.expire_all()
    row = db_session.get(testing_models.RunArtifact, expired.id)
    assert row is not None
    assert row.deleted_at is not None
    assert not (artifact_dir / "runs" / str(run_id) / "dryrun.json").exists()
    # 已清理的证据再下载返回 404
    missing = client.get(f"/api/v1/artifacts/{expired.id}/download")
    assert missing.status_code == 404
    assert missing.json()["message"] == "证据已过保留期，文件已清理"


def test_purge_without_body_only_counts(
    client: TestClient, db_session: Session, artifact_dir: Path
) -> None:
    """不带请求体时按预演处理：不删文件、不改行（安全默认）。"""

    run_id = _execute(client, db_session)
    store = get_artifact_store()
    expired = _seed_artifact(
        db_session,
        run_id,
        kind="nobody",
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        store=store,
    )
    response = client.post("/api/v1/artifacts/purge")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["scanned"] == 1
    assert data["deleted"] == 0
    assert data["failed"] == 0
    db_session.expire_all()
    row = db_session.get(testing_models.RunArtifact, expired.id)
    assert row is not None
    assert row.deleted_at is None
    assert (artifact_dir / "runs" / str(run_id) / "nobody.json").is_file()
    # 显式 dryRun=false 才真删
    real = client.post("/api/v1/artifacts/purge", json={"dryRun": False})
    assert real.status_code == 200, real.text
    assert real.json()["data"]["deleted"] == 1
    assert not (artifact_dir / "runs" / str(run_id) / "nobody.json").exists()


def test_archive_failure_does_not_affect_run(
    client: TestClient, db_session: Session, artifact_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_put(self: LocalArtifactStore, key: str, data: bytes) -> dict[str, object]:
        raise RuntimeError("磁盘写满")

    monkeypatch.setattr(LocalArtifactStore, "put", broken_put)
    run_id = _execute(client, db_session)
    run = db_session.get(testing_models.TestRun, run_id)
    assert run is not None
    # 归档失败不影响执行结果
    assert run.status == "succeeded"
    assert run.passed_count == 1
    assert run.executed_count == 1
    rows = list(
        db_session.scalars(
            select(testing_models.RunArtifact).where(testing_models.RunArtifact.run_id == run_id)
        ).all()
    )
    assert rows == []
    report = db_session.scalar(
        select(testing_models.DataReport).where(testing_models.DataReport.run_id == run_id)
    )
    assert report is not None
    assert len(report.payload["results"]) == 1
