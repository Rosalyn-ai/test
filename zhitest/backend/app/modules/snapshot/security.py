"""US-06.1 归档安全校验。

在解压之前做纯静态检查，任何一项不通过就整体拒绝，不落盘任何文件：
- 归档体积、条目数、解压后总体积、单文件体积、压缩比（防 Zip Bomb）
- 路径穿越（``../``、绝对路径、反斜杠、Windows 盘符、UNC、空字节）
- 软链接 / 特殊设备文件（不信任归档内的文件类型声明）
- 加密条目（无法静态审查其内容）
"""

from __future__ import annotations

import stat
import zipfile
from dataclasses import dataclass

from app.core.errors import AppError

MAX_ARCHIVE_BYTES = 20 * 1024 * 1024  # 上传归档 20 MiB
MAX_ENTRIES = 500  # 条目数
MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024  # 解压后总量 100 MiB
MAX_SINGLE_UNCOMPRESSED = 50 * 1024 * 1024  # 单文件解压后 50 MiB
MAX_COMPRESSION_RATIO = 200  # 单文件压缩比上限
MAX_PATH_LENGTH = 512  # 单条路径长度
MAX_NAME_LENGTH = 255  # 单级文件名长度

# 加密标志（General Purpose Bit 0）
_ENCRYPTED_FLAG = 0x1
# 强加密（AES）额外标志位
_STRONG_ENCRYPTED_FLAG = 0x40


@dataclass(frozen=True)
class SafeEntry:
    """通过校验的归档条目。name 为规范化后的正斜杠相对路径。"""

    info: zipfile.ZipInfo
    name: str
    is_dir: bool


def check_archive_size(size: int) -> None:
    if size <= 0:
        raise AppError(422, "EMPTY_ARCHIVE", "上传文件为空")
    if size > MAX_ARCHIVE_BYTES:
        raise AppError(413, "ARCHIVE_TOO_LARGE", "归档文件不能超过 20 MiB")


def normalize_entry_name(raw: str) -> str:
    """把归档内路径规范化为安全相对路径，拒绝一切越界写法。"""
    if "\x00" in raw:
        raise AppError(422, "UNSAFE_PATH", "归档包含非法空字节路径")
    # 统一分隔符后用 POSIX 语义判定，避免 Windows 反斜杠绕过
    name = raw.replace("\\", "/")
    if not name or name.startswith("/") or name.startswith("//"):
        raise AppError(422, "UNSAFE_PATH", "归档包含绝对路径")
    # Windows 盘符（C:/...）与 UNC 路径
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        raise AppError(422, "UNSAFE_PATH", "归档包含 Windows 盘符路径")
    if len(name) > MAX_PATH_LENGTH:
        raise AppError(422, "UNSAFE_PATH", "归档路径过长")

    parts: list[str] = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise AppError(422, "UNSAFE_PATH", "归档包含路径穿越（..）")
        if len(part) > MAX_NAME_LENGTH:
            raise AppError(422, "UNSAFE_PATH", "归档文件名过长")
        parts.append(part)
    if not parts:
        raise AppError(422, "UNSAFE_PATH", "归档路径无效")
    return "/".join(parts)


def validate_entry(info: zipfile.ZipInfo) -> SafeEntry:
    """校验单个条目：类型、加密、软链接。"""
    flags = info.flag_bits
    if flags & _ENCRYPTED_FLAG or flags & _STRONG_ENCRYPTED_FLAG:
        raise AppError(422, "ENCRYPTED_ENTRY", "不支持加密归档，无法安全审查内容")

    create_system = info.create_system  # 0 = DOS/Windows, 3 = Unix
    external = info.external_attr >> 16
    if create_system == 3:
        mode = external & 0xFFFF
        if stat.S_ISLNK(mode):
            raise AppError(422, "SYMLINK_ENTRY", "归档包含软链接，已拒绝")
        file_type = stat.S_IFMT(mode)
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise AppError(422, "SPECIAL_ENTRY", "归档包含特殊文件类型，已拒绝")
    elif create_system == 0 and external & 0x400:
        # DOS REPARSE_POINT 位常被用来藏软链接 / junction
        raise AppError(422, "SYMLINK_ENTRY", "归档包含重解析点，已拒绝")

    name = normalize_entry_name(info.filename)
    return SafeEntry(info=info, name=name, is_dir=info.is_dir())


def validate_archive(zf: zipfile.ZipFile) -> list[SafeEntry]:
    """全量静态校验归档，返回安全条目清单；失败时不产出任何文件。"""
    entries = zf.infolist()
    if len(entries) > MAX_ENTRIES:
        raise AppError(413, "TOO_MANY_ENTRIES", f"归档条目不能超过 {MAX_ENTRIES} 个")

    safe: list[SafeEntry] = []
    seen: set[str] = set()
    total_uncompressed = 0

    for info in entries:
        entry = validate_entry(info)
        # 目录条目规范化后可能变成同名文件，按路径去重
        key = entry.name + ("/" if entry.is_dir else "")
        if key in seen:
            raise AppError(422, "DUPLICATE_ENTRY", "归档包含重复路径")
        seen.add(key)

        if entry.is_dir:
            safe.append(entry)
            continue

        size = info.file_size
        total_uncompressed += size
        if size > MAX_SINGLE_UNCOMPRESSED:
            raise AppError(413, "FILE_TOO_LARGE", "归档内单个文件超过 50 MiB")
        if total_uncompressed > MAX_TOTAL_UNCOMPRESSED:
            raise AppError(413, "UNCOMPRESSED_TOO_LARGE", "归档解压后总量超过 100 MiB")
        if info.compress_size > 0:
            ratio = size / info.compress_size
            if ratio > MAX_COMPRESSION_RATIO and size > 1024:
                raise AppError(413, "SUSPICIOUS_RATIO", "归档压缩比异常，疑似 Zip Bomb")
        safe.append(entry)

    if not any(not entry.is_dir for entry in safe):
        raise AppError(422, "EMPTY_ARCHIVE", "归档内没有可快照的文件")
    return safe
