"""Prepare a reviewed equality test for a Python function in a source snapshot."""

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.testing import SourceSnapshot, TestCase, TestCaseVersion, TestRun
from app.models.user import User
from app.modules.projects.service import get_owned_project, get_writable_project
from app.modules.testing.service import ACTIVE_RUN, _require_latest, get_version_for_user

PYTEST_METHOD = "PYTEST"


def create_source_case(db: Session, user: User, project_id: UUID, target_id: str, args: list, expected: object):
    project = get_writable_project(db, user, project_id)
    tree = project.target_tree or {}
    source_id = tree.get("snapshotId")
    target = next((item for item in tree.get("targets", []) if item["id"] == target_id), None)
    if not source_id or not target or target["language"] != "python" or target["kind"] != "function":
        raise AppError(422, "INVALID_SOURCE_TARGET", "请选择 ZIP 快照中的 Python 顶层函数")
    if db.get(SourceSnapshot, (project_id, source_id)) is None:
        raise AppError(404, "NOT_FOUND", "源码快照不存在")
    try:
        encoded = json.dumps({"args": args, "expected": expected}, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AppError(422, "INVALID_SOURCE_CASE", "输入和期望值必须是有效 JSON") from exc
    if len(encoded) > 20_000:
        raise AppError(422, "INVALID_SOURCE_CASE", "用例输入和期望值过长")
    code = f'''import asyncio
import importlib.util
import inspect
import json
import sys
from pathlib import Path

def test_source_target():
    source = Path("/work/source") / {target["path"]!r}
    sys.path.insert(0, str(source.parent))
    spec = importlib.util.spec_from_file_location("zhitest_target", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    data = json.loads({encoded!r})
    actual = getattr(module, {target["name"]!r})(*data["args"])
    if inspect.iscoroutine(actual):
        actual = asyncio.run(actual)
    assert actual == data["expected"]
'''
    case = TestCase(project_id=project_id, endpoint_id=None)
    db.add(case)
    db.flush()
    version = TestCaseVersion(
        case_id=case.id, version_number=1, spec_version=1, origin="source",
        name=f"验证 {target['qualifiedName']}"[:200], scenario="函数返回值",
        basis="预期结果由测试人员提供，审核后验证函数返回值。",
        method=PYTEST_METHOD, relative_path=target["path"][:300],
        headers={}, query={}, path_params={}, body={"snapshotId": source_id, "targetId": target_id},
        assertions=[{"type": "equals", "expected": expected}], pytest_code=code, created_by=user.id,
    )
    db.add(version)
    db.flush()
    return version


def queue_source_run(db: Session, user: User, version_id: UUID) -> TestRun:
    version = get_version_for_user(db, user, version_id)
    case = db.get(TestCase, version.case_id)
    project = get_owned_project(db, user, case.project_id)
    db.refresh(project, with_for_update=True)
    _require_latest(db, version)
    if project.status == "archived":
        raise AppError(409, "CONFLICT", "归档项目不能执行")
    if version.method != PYTEST_METHOD or version.review_status != "confirmed" or not version.enabled or not version.pytest_code:
        raise AppError(422, "INVALID_SOURCE_CASE", "请先审核通过该源码用例")
    source_id = (version.body or {}).get("snapshotId")
    if not source_id or db.get(SourceSnapshot, (project.id, source_id)) is None:
        raise AppError(404, "NOT_FOUND", "源码快照不存在")
    active = db.scalar(select(TestRun.id).where(TestRun.project_id == project.id, TestRun.status.in_(ACTIVE_RUN)).limit(1))
    if active:
        raise AppError(409, "RUN_IN_PROGRESS", "该项目已有未结束的执行任务")
    run = TestRun(
        project_id=project.id, created_by=user.id, status="queued", total_count=1,
        snapshot={"mode": "pytest", "snapshotId": source_id, "caseVersionIds": [str(version.id)], "specVersions": [1]},
    )
    db.add(run)
    db.flush()
    return run
