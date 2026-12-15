"""Store execution evidence and expire raw request and response detail."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.errors import AppError
from app.models.testing import DataReport, ArchivedRunEvidence, RunResult


class ArtifactStore:
    retention = timedelta(days=180)

    def archive(self, db: Session, run_id: UUID, payload: dict, expires_at: datetime) -> None:
        db.execute(
            insert(ArchivedRunEvidence)
            .values(run_id=run_id, payload=payload, expires_at=expires_at)
            .on_conflict_do_nothing(index_elements=[ArchivedRunEvidence.run_id])
        )

    def read(self, db: Session, report: DataReport) -> dict:
        deadline = report.payload.get("evidenceExpiresAt")
        if deadline and datetime.fromisoformat(deadline) <= utcnow():
            raise AppError(410, "EVIDENCE_EXPIRED", "测试证据已超过 180 天保留期")
        artifact = db.get(ArchivedRunEvidence, report.run_id)
        if artifact is None:
            raise AppError(404, "EVIDENCE_NOT_FOUND", "此执行任务没有归档证据")
        return artifact.payload

    def cleanup(self, db: Session, now: datetime) -> int:
        run_ids = list(db.scalars(
            delete(ArchivedRunEvidence).where(ArchivedRunEvidence.expires_at <= now).returning(ArchivedRunEvidence.run_id)
        ))
        if not run_ids:
            return 0
        db.execute(
            update(RunResult).where(RunResult.run_id.in_(run_ids)).values(request={}, response_body=None)
        )
        for report in db.scalars(select(DataReport).where(DataReport.run_id.in_(run_ids))):
            report.payload = {
                **report.payload,
                "results": [
                    {**result, "request": {}, "responseBody": None}
                    for result in report.payload.get("results", [])
                ],
            }
        return len(run_ids)
