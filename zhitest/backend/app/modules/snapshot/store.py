"""US-06.1 不可变快照存储。

快照以内容摘要（SHA-256）寻址：同一份归档只会落盘一次，目录名即 digest。
写入采用「临时目录 → 原子重命名」，任何解压失败都不会留下半成品；
目录一旦建立即视为不可变，后续上传相同内容直接复用。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.snapshot import ProjectSnapshot
from app.modules.snapshot.security import SafeEntry, check_archive_size, validate_archive

MANIFEST_NAME = "manifest.json"
FILES_DIR = "files"


def _root() -> Path:
    # 允许通过环境变量覆盖，默认相对后端工作目录
    raw = os.environ.get("ZHITEST_SNAPSHOT_ROOT", ".runtime/snapshots")
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _snapshot_dir(project_id: uuid.UUID, digest: str) -> Path:
    return _root() / str(project_id) / digest


def _write_one(zf: zipfile.ZipFile, entry: SafeEntry, target: Path) -> str:
    """流式解压单个文件到 target（已确认在临时目录内），返回内容 sha256。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with zf.open(entry.info, "r") as src, target.open("wb") as dst:
        while True:
            chunk = src.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            dst.write(chunk)
    return digest.hexdigest()


def _build_digest(records: list[dict[str, Any]]) -> str:
    """内容寻址：规范化 (路径, 内容hash, 大小) 列表后取整体 SHA-256。"""
    canonical = json.dumps(
        [
            {"path": item["path"], "sha256": item["sha256"], "size": item["size"]}
            for item in sorted(records, key=lambda item: item["path"])
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def create_snapshot(
    db: Session,
    *,
    project_id: uuid.UUID,
    owner_id: uuid.UUID,
    original_name: str,
    payload: bytes,
) -> ProjectSnapshot:
    """校验、解压、计算摘要并落库；同内容重复上传返回既有快照。"""
    check_archive_size(len(payload))

    try:
        zf = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise AppError(422, "INVALID_ARCHIVE", "文件不是有效的 ZIP 归档") from exc

    with zf:
        entries = validate_archive(zf)
        files_root = _root()
        files_root.mkdir(parents=True, exist_ok=True)

        # 先在临时目录解压并计算摘要
        staging = Path(tempfile.mkdtemp(prefix="stage-", dir=files_root))
        try:
            records: list[dict[str, Any]] = []
            for entry in entries:
                if entry.is_dir:
                    continue
                relative = Path(*entry.name.split("/"))
                target = staging / FILES_DIR / relative
                # 二次防御：解压目标必须仍在临时目录内
                if FILES_DIR not in target.relative_to(staging).parts:
                    raise AppError(422, "UNSAFE_PATH", "归档路径非法")
                content_hash = _write_one(zf, entry, target)
                records.append(
                    {"path": entry.name, "sha256": content_hash, "size": entry.info.file_size}
                )

            digest = _build_digest(records)
            final_dir = _snapshot_dir(project_id, digest)
            manifest = {
                "algorithm": "sha256",
                "digest": digest,
                "files": sorted(records, key=lambda item: item["path"]),
            }

            if final_dir.exists():
                # 内容寻址命中：丢弃临时目录，复用已有快照
                shutil.rmtree(staging, ignore_errors=True)
            else:
                (staging / MANIFEST_NAME).write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                final_dir.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging, final_dir)
                # 不可变：目录与文件改为只读
                _make_readonly(final_dir)

            # 复用时若数据库记录缺失（例如手工清理过 DB），补建一条
            existing = db.scalar(
                select(ProjectSnapshot).where(
                    ProjectSnapshot.project_id == project_id,
                    ProjectSnapshot.digest == digest,
                )
            )
            if existing is not None:
                return existing

            tree = [
                {"path": item["path"], "size": item["size"], "sha256": item["sha256"]}
                for item in sorted(records, key=lambda item: item["path"])
            ]
            snapshot = ProjectSnapshot(
                project_id=project_id,
                owner_id=owner_id,
                digest=digest,
                original_name=original_name,
                file_count=len(records),
                total_bytes=sum(item["size"] for item in records),
                compressed_bytes=len(payload),
                manifest=manifest,
                tree=tree,
                storage_path=f"{project_id}/{digest}",
            )
            db.add(snapshot)
            db.flush()
            return snapshot
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


def _make_readonly(directory: Path) -> None:
    """尽力将快照标记为只读；Windows / POSIX 均尽最大努力，失败不阻断。"""
    try:
        for child in directory.rglob("*"):
            if child.is_file():
                child.chmod(0o444)
        directory.chmod(0o555)
    except OSError:
        pass


def snapshot_payload(snapshot: ProjectSnapshot) -> dict[str, Any]:
    return {
        "id": str(snapshot.id),
        "digest": snapshot.digest,
        "originalName": snapshot.original_name,
        "fileCount": snapshot.file_count,
        "totalBytes": snapshot.total_bytes,
        "compressedBytes": snapshot.compressed_bytes,
        "tree": snapshot.tree,
        "createdAt": snapshot.created_at.isoformat() if snapshot.created_at else None,
    }


def snapshot_detail(snapshot: ProjectSnapshot) -> dict[str, Any]:
    return {**snapshot_payload(snapshot), "manifest": snapshot.manifest}
