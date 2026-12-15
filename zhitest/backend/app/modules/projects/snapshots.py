"""Validate source ZIPs without writing or executing their entries."""

import hashlib
import io
import ntpath
import stat
import uuid
import zipfile
import zlib
from pathlib import PureWindowsPath

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.testing import SourceSnapshot

MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_ENTRIES = 1000


def _is_reserved_windows_name(part: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def validate_archive(payload: bytes) -> tuple[int, int]:
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise AppError(413, "ZIP_TOO_LARGE", "ZIP 文件超过 10 MiB")

    paths: dict[str, bool] = {}
    file_count = 0
    unpacked = 0
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(item.file_size for item in entries) > MAX_UNPACKED_BYTES:
                raise AppError(413, "ZIP_LIMIT_EXCEEDED", "ZIP 超过条目数或解压大小限制")
            for item in entries:
                name = item.orig_filename.replace("\\", "/")
                parts = (name[:-1] if name.endswith("/") else name).split("/")
                if any(
                    not part or part in {".", ".."} or part.endswith((".", " "))
                    or _is_reserved_windows_name(part)
                    or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
                    for part in parts
                ):
                    raise AppError(422, "ZIP_INVALID_PATH", "ZIP 包含不安全的路径")
                path = "/".join(parts).casefold()
                if path in paths:
                    raise AppError(422, "ZIP_INVALID_PATH", "ZIP 包含重复路径")
                directory = name.endswith("/")
                paths[path] = directory
                kind = stat.S_IFMT(item.external_attr >> 16)
                if kind not in {0, stat.S_IFDIR if directory else stat.S_IFREG}:
                    raise AppError(422, "ZIP_UNSUPPORTED_ENTRY", "ZIP 包含软链接或特殊文件")
                if item.flag_bits & 1:
                    raise AppError(422, "ZIP_ENCRYPTED", "不支持加密 ZIP 条目")
                if item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise AppError(422, "ZIP_UNSUPPORTED_ENTRY", "ZIP 条目须使用 Store 或 Deflate 压缩")
                file_count += int(not directory)
                with archive.open(item) as stream:
                    while chunk := stream.read(65536):
                        unpacked += len(chunk)
                        if unpacked > MAX_UNPACKED_BYTES:
                            raise AppError(413, "ZIP_LIMIT_EXCEEDED", "ZIP 解压内容超过 50 MiB")
            for path in paths:
                parent = path.rpartition("/")[0]
                while parent:
                    if paths.get(parent) is False:
                        raise AppError(422, "ZIP_INVALID_PATH", "ZIP 文件和目录路径发生冲突")
                    parent = parent.rpartition("/")[0]
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError, ValueError, zlib.error) as exc:
        raise AppError(422, "ZIP_INVALID", "无法读取 ZIP 文件或校验条目完整性失败") from exc
    if not file_count:
        raise AppError(422, "ZIP_INVALID", "ZIP 至少需要包含一个文件")
    return file_count, unpacked


def save_snapshot(db: Session, project_id: uuid.UUID, payload: bytes, stats: tuple[int, int]) -> dict[str, str | int]:
    file_count, unpacked = stats
    digest = hashlib.sha256(payload).hexdigest()
    db.execute(
        insert(SourceSnapshot)
        .values(project_id=project_id, digest=digest, archive=payload, file_count=file_count, unpacked_bytes=unpacked)
        .on_conflict_do_nothing(index_elements=[SourceSnapshot.project_id, SourceSnapshot.digest])
    )
    return {"snapshotId": digest, "sha256": digest, "fileCount": file_count, "unpackedBytes": unpacked}
