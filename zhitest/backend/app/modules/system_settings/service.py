"""系统配置的读写与运行时生效。

设计要点：
- 数据库只保存相对默认值的"覆盖项"；没有记录时用 Settings（环境变量 / 代码默认值）。
- 密钥类配置脱敏返回，前端回传 KEEP_SECRET 表示"不修改"。
- 写入后刷新进程内覆盖并清掉 get_settings() 的 lru_cache，
  这样所有通过 get_settings() 读取配置的使用点（白名单、模型、会话时长）立即生效。
- 启动时从数据库装载覆盖项，重启后配置仍然有效。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models.system_setting import SystemSetting
from app.modules.system_settings.registry import (
    BY_KEY,
    SPECS,
    coerce,
    validate_constraints,
)

logger = logging.getLogger("zhitest.settings")

KEEP_SECRET = "__KEEP__"


def report_model_settings(db: Session) -> Settings:
    """Read the committed model settings used by the separate report worker."""
    fields = {"llm.baseUrl": "llm_base_url", "llm.model": "llm_model", "llm.apiKey": "llm_api_key"}
    rows = db.scalars(select(SystemSetting).where(SystemSetting.key.in_(fields)))
    values = {fields[row.key]: row.value for row in rows if isinstance(row.value, str) and row.value.strip()}
    return Settings().model_copy(update=values)


def _default_value(field: str) -> Any:
    """读取未被运行时覆盖的环境变量 / 代码默认值。

    不能直接复用 get_settings()：管理员保存配置后 set_runtime_overrides()
    会把覆盖值写进那个实例，导致 get_all() 返回的 defaultValue 跟着变成当前值，
    前端「恢复默认」就失去了参照。这里构造一个干净的 Settings 实例。
    """
    return getattr(Settings(), field)


def _overrides(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(SystemSetting)).all()
    return {row.key: row.value for row in rows if row.key in BY_KEY}


def _mask(value: Any) -> str:
    text = "" if value is None else str(value)
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * 8}{text[-4:]}"


def get_all(db: Session) -> list[dict[str, Any]]:
    """返回全部可配置项（含当前生效值、来源、是否覆盖）。"""
    overrides = _overrides(db)
    result: list[dict[str, Any]] = []
    for spec in SPECS:
        default = _default_value(spec.field)
        if spec.key in overrides:
            effective = overrides[spec.key]
            source = "database"
            customized = True
        else:
            effective = default
            source = "environment"
            customized = False
        display = _mask(effective) if spec.secret else effective
        result.append(
            {
                "key": spec.key,
                "label": spec.label,
                "group": spec.group,
                "description": spec.description,
                "type": spec.value_type,
                "secret": spec.secret,
                "requiresRestart": spec.requires_restart,
                "value": display,
                "defaultValue": _mask(default) if spec.secret else default,
                "source": source,
                "customized": customized,
            }
        )
    return result


def update_values(
    db: Session, changes: dict[str, Any], actor_id: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    """校验并写入配置覆盖项。

    返回 (更新后的配置清单, 实际写入/删除的 key 列表)。
    密钥项回传 KEEP_SECRET 时保持原值不变；回传空串表示清空并回退默认值。
    实际变更列表供调用方写审计，避免把占位符或空变更记进审计日志。
    """
    normalized: dict[str, Any] = {}
    for key, raw in changes.items():
        spec = BY_KEY.get(key)
        if spec is None:
            raise ValueError(f"未知的配置项: {key}")
        if spec.secret and raw == KEEP_SECRET:
            continue
        value = coerce(spec, raw)
        if spec.key == "limits.logLevel":
            value = value.strip().upper()
        validate_constraints(spec, value)
        normalized[key] = value

    for key, value in normalized.items():
        spec = BY_KEY[key]
        # 空串等价于"回退默认"，直接删掉覆盖记录
        if spec.secret and value == "":
            db.query(SystemSetting).filter(SystemSetting.key == key).delete()
            continue
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if row is None:
            row = SystemSetting(key=key, value=value, updated_by=actor_id)
            db.add(row)
        else:
            row.value = value
            row.updated_by = actor_id

    db.flush()
    apply_overrides(db)
    return get_all(db), sorted(normalized)


def reset_all(db: Session, actor_id: Any) -> list[dict[str, Any]]:
    """删除全部覆盖项，恢复为环境变量 / 代码默认值。"""
    db.query(SystemSetting).delete()
    db.flush()
    apply_overrides(db)
    return get_all(db)


def apply_overrides(db: Session) -> None:
    """把数据库中的覆盖项装载进进程，使 get_settings() 返回生效值。"""
    overrides = _overrides(db)
    runtime = {BY_KEY[key].field: value for key, value in overrides.items()}
    from app.core.config import set_runtime_overrides

    set_runtime_overrides(runtime)
    logger.info("runtime config overrides applied: %s", sorted(runtime))


def load_on_startup() -> None:
    """应用启动时从数据库装载配置覆盖；表不存在或读取失败时降级为默认值。"""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        apply_overrides(db)
    except Exception:
        db.rollback()
        logger.warning("failed to load system settings on startup, using env defaults", exc_info=True)
    finally:
        db.close()
