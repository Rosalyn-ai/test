from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://zhitest:zhitest@127.0.0.1:5432/zhitest_test")
os.environ["ZHITEST_ENV"] = "test"
os.environ["ZHITEST_AUTO_BOOTSTRAP"] = "false"
os.environ["ZHITEST_ADMIN_USERNAME"] = "admin"
os.environ["ZHITEST_ADMIN_PASSWORD"] = "Admin_Pass_123"
os.environ["ZHITEST_ADMIN_DISPLAY_NAME"] = "系统管理员"
os.environ["ZHITEST_COOKIE_SECURE"] = "false"
os.environ["ZHITEST_TRUST_PROXY"] = "false"
os.environ["ZHITEST_SESSION_TTL_SECONDS"] = "7200"
os.environ["ZHITEST_LOG_LEVEL"] = "WARNING"
os.environ["ZHITEST_LLM_API_KEY"] = ""
os.environ["ZHITEST_TARGET_ALLOWLIST"] = "127.0.0.1,localhost,::1"

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings, set_runtime_overrides
from app.db.session import SessionLocal, engine
from app.main import app
from app.modules.bootstrap import bootstrap_admin


@pytest.fixture(scope="session", autouse=True)
def migrated() -> None:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    command.upgrade(cfg, "head")


@pytest.fixture(autouse=True)
def clean_database() -> Generator[None, None, None]:
    _truncate()
    set_runtime_overrides({})
    bootstrap_admin(get_settings())
    yield
    _truncate()
    set_runtime_overrides({})


@pytest.fixture(autouse=True)
def isolated_artifact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """证据归档目录指向临时目录，测试不往仓库里写 var/artifacts。

    归档目录来自配置缓存，改环境变量后必须清缓存才能生效，退出时再清一次，
    避免把临时路径留在缓存里给后续用例使用。
    """

    monkeypatch.setenv("ZHITEST_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    with TestClient(app) as test_client:
        yield test_client


def _truncate() -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE model_call_records, model_budget_counters, model_limit_alerts, model_config_drafts, "
                "system_settings, schedule_events, schedules, defect_candidates, notifications, idempotency_records, "
                "suite_items, suites, project_members, project_environments, data_reports, run_artifacts, "
                "run_results, "
                "test_runs, review_events, test_case_versions, generation_targets, test_cases, "
                "generation_tasks, api_endpoints, audit_logs, projects, user_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )


@pytest.fixture
def db_session() -> Generator[object, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
