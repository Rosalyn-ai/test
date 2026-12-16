"""系统配置的读写与运行时生效。

设计要点：
- 数据库只保存相对默认值的"覆盖项"；没有记录时用 Settings（环境变量 / 代码默认值）。
- 密钥类配置脱敏返回，前端回传 KEEP_SECRET 表示"不修改"。
- 写入后刷新进程内覆盖并清掉 get_settings() 的 lru_cache，
  这样所有通过 get_settings() 读取配置的使用点（白名单、模型、会话时长）立即生效。
- 启动时从数据库装载覆盖项，重启后配置仍然有效。
"""

from __future__ import annotations

import base64
import hmac
import logging
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.models.model_usage import ModelConfigDraft
from app.models.system_setting import SystemSetting
from app.modules.system_settings.registry import (
    BY_KEY,
    SPECS,
    coerce,
    validate_constraints,
)

logger = logging.getLogger("zhitest.settings")

KEEP_SECRET = "__KEEP__"


@dataclass(frozen=True)
class SettingsLoadStatus:
    """启动装载系统配置的结果，供健康检查与配置页展示。"""

    ok: bool
    reason: str | None = None
    overrides: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"status": "ok" if self.ok else "degraded", "code": self.reason, "overrides": self.overrides}


_last_load_status: SettingsLoadStatus | None = None


def settings_load_status() -> SettingsLoadStatus | None:
    """返回最近一次启动装载的状态；尚未启动时为 None。"""
    return _last_load_status


def _secret_cipher() -> Fernet:
    # 与会话签名用途隔离。API 和独立 Worker 使用同一份部署密钥。
    master = Settings().secret_key.strip()
    if len(master) < 32:
        raise ValueError("保存模型密钥前请配置至少 32 位随机 ZHITEST_SECRET_KEY，或使用 ZHITEST_LLM_API_KEY")
    key = hmac.digest(master.encode(), b"zhitest:system_settings:llm.apiKey:v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def _seal(value: str) -> dict[str, str]:
    return {"fernet_v1": _secret_cipher().encrypt(value.encode()).decode("ascii")}


def _value(row: SystemSetting) -> Any:
    if row.key != "llm.apiKey" or isinstance(row.value, str):
        return row.value  # 旧实例的字符串在启动迁移前仍可读取
    try:
        return _secret_cipher().decrypt(row.value["fernet_v1"]).decode("utf-8")
    except (InvalidToken, ValueError, TypeError, KeyError) as exc:
        raise AppError(503, "SETTINGS_KEY_ERROR", "模型密钥无法解密，请检查部署密钥或重新设置模型密钥") from exc


def report_model_settings(db: Session) -> Settings:
    """Read the committed model settings used by the separate report worker."""
    fields = {"llm.baseUrl": "llm_base_url", "llm.model": "llm_model", "llm.apiKey": "llm_api_key"}
    rows = db.scalars(select(SystemSetting).where(SystemSetting.key.in_(fields)))
    values = {}
    for row in rows:
        value = _value(row)
        if isinstance(value, str) and value.strip():
            values[fields[row.key]] = value
    return Settings().model_copy(update=values)


def _overrides(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(SystemSetting)).all()
    return {row.key: _value(row) for row in rows if row.key in BY_KEY}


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
    defaults = Settings()
    result: list[dict[str, Any]] = []
    for spec in SPECS:
        default = getattr(defaults, spec.field)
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

    defaults = Settings()
    changed = []
    for key, value in normalized.items():
        spec = BY_KEY[key]
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key).with_for_update())
        if spec.secret and value == "":
            if row is not None:
                db.delete(row)
                changed.append(key)
            continue
        if row is None and not spec.secret and value == getattr(defaults, spec.field):
            continue
        if row is not None:
            try:
                if _value(row) == value and not (spec.secret and isinstance(row.value, str)):
                    continue
            except AppError:
                # 允许管理员在部署密钥更换后显式覆盖无法解密的旧值。
                if not spec.secret:
                    raise
        stored = _seal(value) if spec.secret else value
        if row is None:
            db.add(SystemSetting(key=key, value=stored, updated_by=actor_id))
        else:
            row.value = stored
            row.updated_by = actor_id
        changed.append(key)

    if changed:
        db.flush()
        apply_overrides(db)
    return get_all(db), sorted(changed)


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
    # 配置变更（尤其是告警阈值与预算上限）后立即按新配置重算告警。
    try:
        from app.modules.system_settings.limits import refresh_alerts

        refresh_alerts(db, get_settings())
    except Exception:
        logger.warning("failed to refresh model limit alerts", exc_info=True)
    logger.info("runtime config overrides applied: %s", sorted(runtime))


def load_on_startup() -> SettingsLoadStatus:
    """应用启动时从数据库装载配置覆盖，并返回可见的装载状态。

    失败时仍降级为环境变量默认值（保证服务可用），但区分解密失败、迁移待处理
    与其他异常，并由 health / settings 概览暴露，避免自定义配置无声失效。
    """
    global _last_load_status
    from app.core.config import runtime_override_fields
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        migration_pending = False
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == "llm.apiKey").with_for_update())
        if row is not None and isinstance(row.value, str) and row.value:
            if len(Settings().secret_key.strip()) >= 32:
                row.value = _seal(row.value)
                db.commit()
            else:
                migration_pending = True
                logger.warning("旧模型密钥仍待加密：缺少至少 32 位 ZHITEST_SECRET_KEY，本次未迁移")
        # apply_overrides 先整体构造 overrides 再一次性 set_runtime_overrides，
        # 解密失败时不会写入半套覆盖，保持这个原子性。
        apply_overrides(db)
        count = len(runtime_override_fields())
        _last_load_status = (
            SettingsLoadStatus(ok=False, reason="SETTINGS_MIGRATION_PENDING", overrides=count)
            if migration_pending
            else SettingsLoadStatus(ok=True, overrides=count)
        )
    except AppError as exc:
        db.rollback()
        logger.error("system settings load failed: %s - %s", exc.code, exc.message)
        _last_load_status = SettingsLoadStatus(ok=False, reason=exc.code)
    except Exception:
        db.rollback()
        logger.exception("system settings load failed, using env defaults")
        _last_load_status = SettingsLoadStatus(ok=False, reason="SETTINGS_LOAD_FAILED")
    finally:
        db.close()
    return _last_load_status


# ---- US-10.2 / AC-23：模型配置草稿与启用门禁 ----

MODEL_CONFIG_KEYS: frozenset[str] = frozenset({"llm.baseUrl", "llm.model", "llm.apiKey"})
DRAFT_KEY = "default"
STATUS_DRAFT = "草稿"
STATUS_INVALID = "验证失败"
STATUS_READY = "可启用"
STATUS_ENABLED = "已启用"
MODEL_CONFIG_STATUSES: tuple[str, ...] = (STATUS_DRAFT, STATUS_INVALID, STATUS_READY, STATUS_ENABLED)


def _draft_row(db: Session) -> ModelConfigDraft | None:
    return db.scalar(select(ModelConfigDraft).where(ModelConfigDraft.key == DRAFT_KEY).with_for_update())


def _draft_secret(row: ModelConfigDraft | None) -> str:
    """读取草稿里的密钥明文，只用于启用时写回配置；接口一律不回显。"""
    if row is None or row.api_key is None:
        return ""
    if isinstance(row.api_key, str):
        return row.api_key
    try:
        return _secret_cipher().decrypt(row.api_key["fernet_v1"]).decode("utf-8")
    except (InvalidToken, ValueError, TypeError, KeyError) as exc:
        raise AppError(503, "SETTINGS_KEY_ERROR", "模型密钥无法解密，请检查部署密钥或重新设置模型密钥") from exc


def _model_validation_errors(base_url: str, model: str) -> list[str]:
    errors: list[str] = []
    for key, value in (("llm.baseUrl", base_url), ("llm.model", model)):
        spec = BY_KEY[key]
        try:
            validate_constraints(spec, coerce(spec, value))
        except ValueError as exc:
            errors.append(str(exc))
    return errors


def _draft_status(row: ModelConfigDraft | None) -> tuple[str, list[str]]:
    if row is None:
        return STATUS_DRAFT, []
    errors = _model_validation_errors(row.base_url, row.model)
    if errors:
        return STATUS_INVALID, errors
    if row.enabled:
        return STATUS_ENABLED, errors
    return STATUS_READY, errors


def model_config_view(db: Session) -> dict[str, Any]:
    """配置页用的模型配置状态，密钥只回掩码，不回明文或密文。"""
    row = _draft_row(db)
    status, errors = _draft_status(row)
    return {
        "status": status,
        "statuses": list(MODEL_CONFIG_STATUSES),
        "reasons": errors,
        "canEnable": status == STATUS_READY,
        "enabled": bool(row and row.enabled),
        "values": {
            "llm.baseUrl": row.base_url if row else "",
            "llm.model": row.model if row else "",
            "llm.apiKey": _mask(_draft_secret(row)),
        },
        "updatedAt": row.updated_at.isoformat() if row and row.updated_at else None,
    }


def save_model_draft(db: Session, changes: dict[str, Any], actor_id: Any) -> dict[str, Any]:
    """保存模型配置草稿（允许校验不通过），不写入覆盖项、不改变运行时配置。

    无效配置可存草稿但不可启用：状态由实际校验结果推导，密钥加密存储且只回掩码。
    """
    for key in changes:
        if key not in MODEL_CONFIG_KEYS:
            raise ValueError(f"未知的模型配置项: {key}")
    row = _draft_row(db)
    if row is None:
        row = ModelConfigDraft(key=DRAFT_KEY, status=STATUS_DRAFT, validation_errors=[], enabled=False)
        db.add(row)
        db.flush()
    for key, raw in changes.items():
        if key == "llm.apiKey":
            if raw == KEEP_SECRET:
                continue
            value = coerce(BY_KEY[key], raw)
            row.api_key = _seal(value) if value else None
        elif key == "llm.baseUrl":
            row.base_url = str(coerce(BY_KEY[key], raw))[:2000]
        else:
            row.model = str(coerce(BY_KEY[key], raw))[:128]
    row.enabled = False  # 新草稿需重新通过校验并显式启用，不改变已冻结任务
    status, errors = _draft_status(row)
    row.status = status
    row.validation_errors = errors
    row.updated_by = actor_id
    db.flush()
    return model_config_view(db)


def enable_model_config(db: Session, actor_id: Any) -> dict[str, Any]:
    """连通性/结构化输出校验通过后启用模型配置；校验失败时拒绝启用并给出原因。"""
    row = _draft_row(db)
    if row is None:
        raise AppError(422, "MODEL_CONFIG_NOT_ENABLEABLE", "尚无模型配置草稿，请先保存草稿")
    if row.enabled:
        return model_config_view(db)  # 幂等：重复启用不产生新覆盖或新审计
    errors = _model_validation_errors(row.base_url, row.model)
    if errors:
        row.status = STATUS_INVALID
        row.validation_errors = errors
        db.flush()
        raise AppError(422, "MODEL_CONFIG_NOT_ENABLEABLE", "模型配置校验未通过，不可启用：" + "；".join(errors))
    changes: dict[str, Any] = {"llm.baseUrl": row.base_url, "llm.model": row.model}
    secret = _draft_secret(row)
    if secret:
        changes["llm.apiKey"] = secret
    update_values(db, changes, actor_id)
    row = _draft_row(db)
    if row is None:
        raise AppError(422, "MODEL_CONFIG_NOT_ENABLEABLE", "模型配置草稿已丢失，请重新保存")
    row.enabled = True
    row.status = STATUS_ENABLED
    row.validation_errors = []
    row.updated_by = actor_id
    db.flush()
    return model_config_view(db)