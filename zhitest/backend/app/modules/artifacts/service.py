"""US-08.4 执行证据归档与保留期清理。

证据 = 一次执行的完整快照（计数、快照、覆盖率、逐条结果）。归档失败绝不能
影响执行结果：`archive_run_safely` 用 SAVEPOINT 包住写入，失败只记日志。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.errors import AppError
from app.execution.artifact_store import ArtifactStore, get_artifact_store
from app.models.testing import RunArtifact, RunResult, TestRun
from app.models.user import User
from app.modules.testing.service import get_run, pass_rate

logger = logging.getLogger("zhitest.artifacts")

EVIDENCE_KIND = "evidence"
EVIDENCE_MEDIA_TYPE = "application/json"
EVIDENCE_SUFFIX = ".json"
MAX_PURGE_ERRORS = 20


def build_evidence_payload(db: Session, run: TestRun) -> dict[str, Any]:
    """组装证据 JSON。响应体沿用 RunResult 里已截断到 20000 字的内容。"""

    rate, text = pass_rate(run.passed_count, run.assertion_failed_count)
    results = list(
        db.scalars(
            select(RunResult).where(RunResult.run_id == run.id).order_by(RunResult.ordinal)
        ).all()
    )
    return {
        "runId": str(run.id),
        "projectId": str(run.project_id),
        "status": run.status,
        "counts": {
            "totalCount": run.total_count,
            "executedCount": run.executed_count,
            "passedCount": run.passed_count,
            "assertionFailedCount": run.assertion_failed_count,
            "executionErrorCount": run.execution_error_count,
            "skippedCount": run.skipped_count,
        },
        "passRate": rate,
        "passRateText": text,
        "snapshot": run.snapshot,
        "coverage": run.coverage,
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
        "results": [
            {
                "caseVersionId": str(item.case_version_id),
                "ordinal": item.ordinal,
                "status": item.status,
                "request": item.request,
                "responseStatus": item.response_status,
                "responseBody": item.response_body,
                "errorClass": item.error_class,
                "errorMessage": item.error_message,
                "assertionResults": item.assertion_results,
                "attemptCount": item.attempt_count,
            }
            for item in results
        ],
    }


def archive_run(
    db: Session,
    run: TestRun,
    *,
    store: ArtifactStore | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> RunArtifact:
    """归档一次执行的证据，幂等：同一 run 重复调用不会重复写文件。"""

    active_store = store if store is not None else get_artifact_store()
    existing = db.scalar(
        select(RunArtifact).where(
            RunArtifact.run_id == run.id, RunArtifact.kind == EVIDENCE_KIND
        )
    )
    if existing is not None and existing.deleted_at is None:
        return existing

    payload = build_evidence_payload(db, run)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    key = f"runs/{run.id}/evidence{EVIDENCE_SUFFIX}"
    stored = active_store.put(key, data)
    created_at = now or utcnow()
    days = retention_days if retention_days is not None else _retention_days()
    expires_at = created_at + timedelta(days=max(0, int(days)))
    if existing is not None:
        # 行已被保留期清理过（软删除）：复用同一行，避免唯一约束冲突。
        existing.media_type = EVIDENCE_MEDIA_TYPE
        existing.storage = "local"
        existing.object_key = key
        existing.size_bytes = int(stored.get("size") or 0)
        existing.sha256 = str(stored.get("sha256") or "")
        existing.created_at = created_at
        existing.expires_at = expires_at
        existing.deleted_at = None
        db.flush()
        return existing
    row = RunArtifact(
        run_id=run.id,
        kind=EVIDENCE_KIND,
        media_type=EVIDENCE_MEDIA_TYPE,
        storage="local",
        object_key=key,
        size_bytes=int(stored.get("size") or 0),
        sha256=str(stored.get("sha256") or ""),
        created_at=created_at,
        expires_at=expires_at,
        deleted_at=None,
    )
    db.add(row)
    db.flush()
    return row


def archive_run_safely(db: Session, run: TestRun) -> bool:
    """安全归档：失败只记日志并返回 False，不回滚也不改变执行结果。"""

    try:
        with db.begin_nested():
            archive_run(db, run)
        return True
    except Exception as exc:  # noqa: BLE001 - 归档失败不得影响执行结果
        logger.warning("证据归档失败 run=%s: %s", run.id, exc)
        return False


def artifact_payload(row: RunArtifact) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "runId": str(row.run_id),
        "kind": row.kind,
        "mediaType": row.media_type,
        "storage": row.storage,
        "sizeBytes": row.size_bytes,
        "sha256": row.sha256,
        "createdAt": row.created_at.isoformat(),
        "expiresAt": row.expires_at.isoformat(),
    }


def list_run_artifacts(db: Session, user: User, run_id: uuid.UUID) -> list[dict[str, Any]]:
    """列出某次执行未清理的证据。跨项目返回 404（get_run 内做归属校验）。"""

    run = get_run(db, user, run_id)
    rows = list(
        db.scalars(
            select(RunArtifact)
            .where(RunArtifact.run_id == run.id, RunArtifact.deleted_at.is_(None))
            .order_by(RunArtifact.created_at.desc())
        ).all()
    )
    return [artifact_payload(row) for row in rows]


def read_run_artifact(
    db: Session, user: User, artifact_id: uuid.UUID
) -> tuple[RunArtifact, bytes]:
    """读取证据文件内容，并做归属与清理状态校验。"""

    row = db.get(RunArtifact, artifact_id)
    if row is None:
        raise AppError(404, "NOT_FOUND", "资源不存在")
    get_run(db, user, row.run_id)
    if row.deleted_at is not None:
        raise AppError(404, "NOT_FOUND", "证据已过保留期，文件已清理")
    store = get_artifact_store()
    try:
        data = store.read(row.object_key)
    except (FileNotFoundError, ValueError) as exc:
        raise AppError(404, "NOT_FOUND", "证据文件不存在") from exc
    return row, data


def purge_expired_artifacts(
    db: Session,
    *,
    now: datetime | None = None,
    store: ArtifactStore | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """清理过期证据：删文件 + 软删除行。不 commit，由调用方决定事务边界。"""

    moment = now or datetime.now(timezone.utc)
    rows = list(
        db.scalars(
            select(RunArtifact).where(
                RunArtifact.expires_at <= moment, RunArtifact.deleted_at.is_(None)
            )
        ).all()
    )
    if dry_run:
        # 预演只统计，不删文件也不改行。
        return {"scanned": len(rows), "deleted": 0, "failed": 0, "errors": []}
    active_store = store if store is not None else get_artifact_store()
    deleted = 0
    errors: list[dict[str, Any]] = []
    for row in rows:
        try:
            # 文件不存在不算失败（可能已被人工清理）。
            active_store.delete(row.object_key)
            row.deleted_at = moment
            deleted += 1
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响其它行
            if len(errors) < MAX_PURGE_ERRORS:
                errors.append(
                    {
                        "artifactId": str(row.id),
                        "message": f"{type(exc).__name__}: {exc}"[:200],
                    }
                )
    return {
        "scanned": len(rows),
        "deleted": deleted,
        "failed": len(rows) - deleted,
        "errors": errors,
    }


def _retention_days() -> int:
    from app.core.config import get_settings

    return int(get_settings().artifact_retention_days or 0)
