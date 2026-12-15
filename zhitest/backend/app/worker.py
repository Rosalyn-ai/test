"""独立 Worker：轮询生成任务和执行任务。

不使用 Celery。任务状态在 PostgreSQL 里，Phase 2 没有 Redis。
本进程只发 HTTP 测试，不执行用户源码。
"""

from __future__ import annotations

import logging
import socket
import time
from threading import Thread

from sqlalchemy import select, text

from app.core.clock import utcnow
from app.core.logging import setup_logging
from app.db.session import SessionLocal, engine
from app.execution.runner import execute_run
from app.models.testing import GenerationTask
from app.modules.testing.artifacts import ArtifactStore
from app.modules.testing.service import claim_run, process_generation_task, process_next_report_analysis

logger = logging.getLogger("zhitest.worker")


def tick(worker_id: str) -> bool:
    db = SessionLocal()
    try:
        from app.modules.platform.service import recover_stale_runs

        recover_stale_runs(db)
        db.commit()
        # US-08.4：每轮顺带清理过期证据。清理失败不影响本轮任务处理。
        try:
            from app.modules.artifacts.service import purge_expired_artifacts

            purge_expired_artifacts(db)
            db.commit()
        except Exception:
            logger.warning("清理过期证据失败，本轮跳过", exc_info=True)
            db.rollback()
    finally:
        db.close()
    db = SessionLocal()
    try:
        run_id = claim_run(db, worker_id)
    finally:
        db.close()
    if run_id is None:
        return False
    db = SessionLocal()
    try:
        execute_run(db, run_id)
    except Exception:
        logger.exception("run %s failed", run_id)
        _mark_run_failed(run_id)
    finally:
        db.close()
    return True


def _mark_run_failed(run_id: object) -> None:
    from datetime import datetime, timezone

    from app.models.testing import TestRun
    from app.modules.testing.service import _write_report

    db = SessionLocal()
    try:
        run = db.get(TestRun, run_id)
        if run is None or run.status in {"succeeded", "failed", "aborted", "cancelled"}:
            return
        run.status = "failed"
        run.abort_reason = "Worker 执行故障，已保留已完成的结果"
        run.finished_at = datetime.now(timezone.utc)
        _write_report(db, run)
        db.commit()
    finally:
        db.close()


def tick_generation() -> bool:
    with SessionLocal() as db:
        candidates = list(db.scalars(
            select(GenerationTask.id)
            .where(GenerationTask.status.in_(["queued", "running"]))
            .order_by(GenerationTask.created_at, GenerationTask.id)
        ))
    for task_id in candidates:
        # The PostgreSQL session holds the lock across per-target commits.
        # PostgreSQL releases it if the worker's connection closes unexpectedly.
        lock_key = int.from_bytes(task_id.bytes[:8], signed=True)
        with engine.connect() as connection:
            locked = connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})
            if not locked:
                continue
            try:
                connection.commit()
                with SessionLocal(bind=connection) as db:
                    process_generation_task(db, task_id)
            finally:
                try:
                    connection.rollback()
                    connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                except Exception:
                    connection.invalidate()
                    raise
        return True
    return False


def poll_generation() -> None:
    while True:
        try:
            if tick_generation():
                continue
        except Exception:
            logger.exception("generation worker failed")
        time.sleep(0.5)


def main() -> None:
    setup_logging("INFO")
    worker_id = socket.gethostname()
    logger.info("worker %s started", worker_id)
    Thread(target=poll_generation, name="generation-worker", daemon=True).start()
    Thread(target=poll_report_analysis, name="report-analysis-worker", daemon=True).start()
    next_cleanup = time.monotonic()
    while True:
        if time.monotonic() >= next_cleanup:
            try:
                with SessionLocal.begin() as db:
                    ArtifactStore().cleanup(db, utcnow())
            except Exception:
                logger.exception("evidence cleanup failed")
                next_cleanup = time.monotonic() + 60
            else:
                next_cleanup = time.monotonic() + 3600
        worked = tick(worker_id)
        if not worked:
            time.sleep(0.5)


def poll_report_analysis() -> None:
    while True:
        try:
            with SessionLocal.begin() as db:
                worked = process_next_report_analysis(db)
            if worked:
                continue
        except Exception:
            logger.exception("report analysis worker failed")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
