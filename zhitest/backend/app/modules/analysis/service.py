"""US-06.2 可测目标树服务：拉取仓库文本、静态分析、归属接口并落库。

链路只在内存里对文本做解析（`ast.parse` / 正则），不 import、不执行用户代码。
单个文件拉取或解析失败只记录 skip，不中断整体生成。
"""

from __future__ import annotations

import io
import uuid
import zipfile
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.errors import AppError
from app.models.testing import ApiEndpoint, SourceSnapshot
from app.models.project import Project
from app.models.user import User
from app.modules.analysis.target_tree import (
    analyze_sources,
    attribute_endpoints,
    is_analyzable,
)
from app.modules.audit.service import write_audit
from app.modules.github import service as github_service
from app.modules.projects.service import get_owned_project, get_writable_project

MAX_SKIPPED = 20
DEFAULT_MAX_FILES = 200
# 匿名 GitHub API 只有 60 次/小时，未配 token 时先把单次分析上限收窄到 50 个文件，
# 否则一上来就可能把整小时配额耗尽，用户还看不出为什么树是残的。
ANONYMOUS_MAX_FILES = 50
RATE_LIMIT_REASON = "GitHub API 限流，已停止继续拉取"


def build_target_tree(
    db: Session,
    user: User,
    project_id: uuid.UUID,
    repo_url: str,
    ref: str = "",
    *,
    fetcher: Callable[[str], str] | None = None,
    max_files: int = DEFAULT_MAX_FILES,
) -> dict[str, Any]:
    """生成并保存可测目标树。

    步骤：校验项目归属 → 解析仓库与分支 → 列出可分析文件 → 逐个取文本
    → 静态分析 → 归属接口契约 → 落库 `project.target_tree` → 写审计。
    """

    project = get_owned_project(db, user, project_id)
    parsed = github_service.parse_github_url(repo_url)
    owner = parsed["owner"]
    repo = parsed["repo"]
    pinned_ref = (ref or "").strip() or github_service.resolve_ref(
        parsed, str(github_service.repo_meta(owner, repo)["defaultBranch"] or "main")
    )

    candidates = [path for path in github_service.repo_tree(owner, repo, pinned_ref) if is_analyzable(path)]
    candidates = sorted(set(candidates))[:_file_limit(max_files)]

    files: dict[str, str] = {}
    skipped: list[dict[str, str]] = []
    rate_limited = False
    for path in candidates:
        try:
            text = fetcher(path) if fetcher is not None else github_service.fetch_file(owner, repo, pinned_ref, path)
        except AppError as exc:
            if exc.status_code == 429 or exc.code == "RATE_LIMITED":
                # 限流之后继续请求只会逐个失败，既慢又拿不到数据，立即止损。
                if len(skipped) < MAX_SKIPPED:
                    skipped.append({"path": path, "reason": RATE_LIMIT_REASON})
                rate_limited = True
                break
            if len(skipped) < MAX_SKIPPED:
                skipped.append({"path": path, "reason": _reason_of(exc)})
            continue
        except Exception as exc:  # UnicodeDecodeError / 网络异常等只跳过该文件
            if len(skipped) < MAX_SKIPPED:
                skipped.append({"path": path, "reason": _reason_of(exc)})
            continue
        if not isinstance(text, str):
            if len(skipped) < MAX_SKIPPED:
                skipped.append({"path": path, "reason": "文件内容不是文本"})
            continue
        files[path] = text

    warning: str | None = None
    if rate_limited:
        warning = (
            f"GitHub API 匿名限流（60 次/小时），仅分析了前 {len(files)} 个文件；"
            "配置 ZHITEST_GITHUB_TOKEN 后可完整分析"
        )

    return _store_tree(db, user, project, files, skipped, warning, {
        "repoUrl": repo_url, "ref": pinned_ref,
    })


def build_snapshot_tree(db: Session, user: User, project_id: uuid.UUID, snapshot_id: str) -> dict[str, Any]:
    project = get_owned_project(db, user, project_id)
    snapshot = db.get(SourceSnapshot, (project.id, snapshot_id))
    if snapshot is None:
        raise AppError(404, "NOT_FOUND", "找不到该项目的源码快照")
    files: dict[str, str] = {}
    skipped: list[dict[str, str]] = []
    with zipfile.ZipFile(io.BytesIO(snapshot.archive)) as archive:
        entries = sorted(
            (entry for entry in archive.infolist() if not entry.is_dir() and is_analyzable(entry.filename)),
            key=lambda entry: entry.filename,
        )
        for entry in entries[:DEFAULT_MAX_FILES]:
            path = entry.filename.replace("\\", "/")
            try:
                files[path] = archive.read(entry).decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                if len(skipped) < MAX_SKIPPED:
                    skipped.append({"path": path, "reason": _reason_of(exc)})
    warning = f"仅分析前 {DEFAULT_MAX_FILES} 个源码文件" if len(entries) > DEFAULT_MAX_FILES else None
    return _store_tree(db, user, project, files, skipped, warning, {"snapshotId": snapshot_id})


def _store_tree(
    db: Session,
    user: User,
    project: Project,
    files: dict[str, str],
    skipped: list[dict[str, str]],
    warning: str | None,
    source: dict[str, str],
) -> dict[str, Any]:
    project = get_writable_project(db, user, project.id)
    analysis = analyze_sources(files)
    endpoints = [
        {"id": str(item.id), "method": item.method, "path": item.path}
        for item in db.scalars(
            select(ApiEndpoint).where(
                ApiEndpoint.project_id == project.id,
                ApiEndpoint.disabled.is_(False),
            )
        ).all()
    ]
    attribution = attribute_endpoints(endpoints, analysis["targets"])

    payload: dict[str, Any] = {
        "projectId": str(project.id),
        **source,
        "analyzedAt": utcnow().isoformat(),
        "stats": analysis["stats"],
        "tree": analysis["tree"],
        "targets": analysis["targets"],
        "parseErrors": analysis["parseErrors"],
        "attribution": attribution,
        "skipped": skipped,
        # warning 始终存在：没触发限流时为 None，前端无需做键存在性判断。
        "warning": warning,
    }
    project.target_tree = payload
    write_audit(
        db,
        action="project.target_tree",
        actor_id=user.id,
        resource_type="project",
        resource_id=str(project.id),
        detail={
            **source,
            "targetCount": analysis["stats"]["targetCount"],
            "endpointCount": len(endpoints),
            "fileCount": len(files),
            "rateLimited": bool(warning and "限流" in warning),
        },
    )
    db.flush()
    return payload


def get_target_tree(db: Session, user: User, project_id: uuid.UUID) -> dict[str, Any]:
    """读取已生成的可测目标树；未生成时返回 404。"""

    project = get_owned_project(db, user, project_id)
    stored = project.target_tree
    if not isinstance(stored, dict) or not stored:
        raise AppError(404, "NOT_FOUND", "尚未生成可测目标树")
    return stored


def _file_limit(max_files: int) -> int:
    """按是否配置 GitHub token 决定单次最多分析多少文件。"""

    requested = max(1, int(max_files))
    try:
        from app.core.config import get_settings

        token = str(getattr(get_settings(), "github_token", "") or "").strip()
    except Exception:  # 配置读取异常时按请求值处理，不影响主流程
        return requested
    return requested if token else min(requested, ANONYMOUS_MAX_FILES)


def _reason_of(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {message}"[:200]
