"""US-08.4 证据归档存储接口与本地实现。

保留期到期后由 `purge_expired_artifacts` 删除物理文件；对象键只允许仓库内的
相对路径，避免 `../` 穿越到归档根目录之外。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Protocol


class ArtifactStore(Protocol):
    """归档对象存储接口。后续接对象存储时只要实现这四个方法。"""

    def put(self, key: str, data: bytes) -> dict[str, Any]:
        """写入对象，返回 `{"key", "size", "sha256"}`。"""

    def read(self, key: str) -> bytes:
        """读取对象；不存在时抛 FileNotFoundError。"""

    def delete(self, key: str) -> bool:
        """删除对象；不存在返回 False。"""

    def exists(self, key: str) -> bool:
        """对象是否存在。"""


class LocalArtifactStore:
    """本地文件系统实现。写入走 `.tmp` + `os.replace`，保证原子替换。"""

    def __init__(self, root: Path | str = "var/artifacts") -> None:
        self.root = Path(root)

    def _resolve(self, key: str) -> Path:
        normalized = str(key or "").replace("\\", "/").strip()
        if not normalized or normalized.startswith("/"):
            raise ValueError("非法的对象键")
        parts = [part for part in normalized.split("/") if part not in {"", "."}]
        if not parts or any(part == ".." for part in parts):
            raise ValueError("非法的对象键")
        root = self.root.resolve()
        target = (root / Path(*parts)).resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError("非法的对象键")
        return target

    def put(self, key: str, data: bytes) -> dict[str, Any]:
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = bytes(data)
        temp = target.with_name(target.name + ".tmp")
        temp.write_bytes(payload)
        os.replace(temp, target)
        return {
            "key": key,
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    def read(self, key: str) -> bytes:
        target = self._resolve(key)
        if not target.is_file():
            raise FileNotFoundError(key)
        return target.read_bytes()

    def delete(self, key: str) -> bool:
        target = self._resolve(key)
        if not target.is_file():
            return False
        target.unlink()
        return True

    def exists(self, key: str) -> bool:
        try:
            return self._resolve(key).is_file()
        except ValueError:
            return False


def get_artifact_store(settings: Any | None = None, root: Path | str | None = None) -> ArtifactStore:
    """取归档存储。root 优先级：显式参数 > 配置 artifact_dir。"""

    if root is not None:
        return LocalArtifactStore(root)
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    return LocalArtifactStore(getattr(settings, "artifact_dir", "var/artifacts"))
