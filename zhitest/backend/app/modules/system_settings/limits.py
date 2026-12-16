"""US-10.2 模型调用计量、限额预留与阈值告警。

设计要点：
- FR-COM-02：一个接口/源码目标的一次生成操作最多调用模型 2 次；修正与传输重试
  共享同一份操作级预算，不分别累计。
- 调用前先「预留」次数并立即提交，预留用行锁串行化，因此并发下也不会突破限额；
  生成失败时预留不回滚（调用确实发生过），草稿也不删除。
- 调用记录只含模型、Prompt 版本、策略、输入版本、耗时、用量与结果，不存密钥。
- 达到告警阈值或上限时产生幂等告警（按自然日 + 级别 + 指标去重），管理员可在
  配置页看到；配置修改后立即按新阈值重新计算。
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.models.model_usage import ModelBudgetCounter, ModelCallRecord, ModelLimitAlert
from app.modules.audit.service import write_audit

logger = logging.getLogger("zhitest.model-limits")

GLOBAL_OPERATION_KEY = "*"
PROMPT_VERSION = "generate-v1"
STRATEGY = "retry-correction-shared-budget"
USAGE_KEYS: tuple[str, ...] = ("prompt_tokens", "completion_tokens", "total_tokens")
ALERT_METRICS: dict[str, str] = {"modelCalls": "模型调用次数", "tokenUsage": "模型 Token 用量"}


class ModelLimitExceeded(Exception):
    """调用前被限额拒绝，携带独立失败原因码，供生成目标单独记录。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LimitConfig:
    max_calls_per_generation: int
    call_budget_per_day: int
    token_budget_per_day: int
    alert_threshold_percent: int


def limit_config(settings: Settings | None = None) -> LimitConfig:
    """读取生效中的限额配置（运行时覆盖已由 get_settings() 处理）。"""
    current = settings or get_settings()
    return LimitConfig(
        max_calls_per_generation=int(current.llm_max_calls_per_generation),
        call_budget_per_day=int(current.llm_call_budget_per_day),
        token_budget_per_day=int(current.llm_token_budget_per_day),
        alert_threshold_percent=int(current.llm_alert_threshold_percent),
    )


def day_key(now: datetime | None = None) -> str:
    """按 UTC 自然日划分预算窗口。"""
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def generation_operation_key(task_id: Any, target_id: Any) -> str:
    """一次生成操作的稳定标识：任务 + 生成目标。"""
    return f"generation:{task_id}:{target_id}"


def _counter(db: Session, day: str, operation_key: str, *, lock: bool = False) -> ModelBudgetCounter:
    db.execute(
        pg_insert(ModelBudgetCounter)
        .values(id=uuid.uuid4(), day_key=day, operation_key=operation_key)
        .on_conflict_do_nothing(constraint="uq_model_budget_counters_day_operation")
    )
    query = select(ModelBudgetCounter).where(
        ModelBudgetCounter.day_key == day, ModelBudgetCounter.operation_key == operation_key
    )
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:  # 理论不可达：冲突忽略后必然存在该行
        raise RuntimeError("模型预算计数器初始化失败")
    return row


def reserve_call(db: Session, operation_key: str, settings: Settings | None = None) -> None:
    """调用前预留一次额度；超限时抛 ModelLimitExceeded，不产生额外模型调用。

    预留立即提交，避免生成过程失败回滚时把已发生的调用额度退回。
    """
    config = limit_config(settings)
    day = day_key()
    global_row = _counter(db, day, GLOBAL_OPERATION_KEY, lock=True)
    operation_row = _counter(db, day, operation_key, lock=True)
    if global_row.used_calls >= config.call_budget_per_day:
        db.rollback()
        raise ModelLimitExceeded(
            "BUDGET_EXHAUSTED",
            f"每日模型调用次数已用尽（{global_row.used_calls}/{config.call_budget_per_day}），本次生成未发起调用",
        )
    if global_row.used_tokens >= config.token_budget_per_day:
        db.rollback()
        raise ModelLimitExceeded(
            "TOKEN_BUDGET_EXHAUSTED",
            f"每日模型用量已用尽（{global_row.used_tokens}/{config.token_budget_per_day}），本次生成未发起调用",
        )
    if operation_row.used_calls >= config.max_calls_per_generation:
        db.rollback()
        raise ModelLimitExceeded(
            "OPERATION_CALL_LIMIT",
            f"单次生成最多调用模型 {config.max_calls_per_generation} 次，修正与重试共享该预算",
        )
    global_row.used_calls += 1
    operation_row.used_calls += 1
    db.commit()
    refresh_alerts(db, settings)
    db.commit()


def preflight_limits(db: Session, settings: Settings | None = None) -> None:
    """FR-TASK-01：提交生成任务前统一校验预算和资源，返回独立失败原因。"""
    config = limit_config(settings)
    row = _counter(db, day_key(), GLOBAL_OPERATION_KEY, lock=True)
    if row.used_calls >= config.call_budget_per_day:
        db.rollback()
        raise AppError(429, "BUDGET_EXHAUSTED", f"每日模型调用次数已用尽（{row.used_calls}/{config.call_budget_per_day}）")
    if row.used_tokens >= config.token_budget_per_day:
        db.rollback()
        raise AppError(429, "TOKEN_BUDGET_EXHAUSTED", f"每日模型用量已用尽（{row.used_tokens}/{config.token_budget_per_day}）")


def sanitize_usage(usage: Any) -> dict[str, int]:
    """只保留数值型 token 用量，杜绝把请求体或密钥写进调用记录。"""
    result: dict[str, int] = {}
    if not isinstance(usage, dict):
        return result
    for key in USAGE_KEYS:
        raw = usage.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        result[key] = max(0, int(raw))
    if result and "total_tokens" not in result:
        result["total_tokens"] = result.get("prompt_tokens", 0) + result.get("completion_tokens", 0)
    return result


def classify_model_failure(exc: BaseException) -> str:
    """把异常归为独立失败原因码（AC-19：超时、限流、结构非法等分别记录）。"""
    name = type(exc).__name__.lower()
    text = str(exc)
    if "timeout" in name or "超时" in text:
        return "TIMEOUT"
    if "429" in text or "rate" in name or "限流" in text:
        return "RATE_LIMITED"
    if isinstance(exc, (ValueError, TypeError)) and any(
        marker in text for marker in ("模型输出", "生成结果为空", "用例", "不是对象", "json", "结构")
    ):
        return "INVALID_STRUCTURE"
    return "CALL_FAILED"


def elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def record_call(
    db: Session,
    *,
    operation_key: str,
    model: str,
    prompt_version: str = PROMPT_VERSION,
    strategy: str = STRATEGY,
    input_version: str = "",
    duration_ms: int = 0,
    usage: Any = None,
    result: str,
    failure_reason: str | None = None,
) -> ModelCallRecord | None:
    """幂等写入一条调用记录；并发下唯一约束冲突时重算序号再试一次。"""
    clean_usage = sanitize_usage(usage)
    for _ in range(2):
        count = db.scalar(
            select(func.count()).select_from(ModelCallRecord).where(ModelCallRecord.operation_key == operation_key)
        ) or 0
        record = ModelCallRecord(
            operation_key=str(operation_key)[:128],
            attempt_no=int(count) + 1,
            model=str(model or "unknown")[:128],
            prompt_version=str(prompt_version or PROMPT_VERSION)[:64],
            strategy=str(strategy or STRATEGY)[:64],
            input_version=str(input_version or "")[:64],
            duration_ms=max(0, int(duration_ms)),
            usage=clean_usage,
            result=result,
            failure_reason=(str(failure_reason)[:64] if failure_reason else None),
        )
        db.add(record)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        tokens = clean_usage.get("total_tokens", 0)
        if tokens:
            row = _counter(db, day_key(), GLOBAL_OPERATION_KEY, lock=True)
            row.used_tokens += tokens
            db.commit()
            refresh_alerts(db)
            db.commit()
        return record
    logger.warning("模型调用记录写入冲突，跳过本次记录 operation=%s", operation_key)
    return None


def refresh_alerts(db: Session, settings: Settings | None = None) -> list[ModelLimitAlert]:
    """按当前配置重算并幂等产生阈值告警；配置改动后在配置页立即可见。"""
    config = limit_config(settings)
    day = day_key()
    row = _counter(db, day, GLOBAL_OPERATION_KEY)
    values = {"modelCalls": row.used_calls, "tokenUsage": row.used_tokens}
    limits = {"modelCalls": config.call_budget_per_day, "tokenUsage": config.token_budget_per_day}
    for metric, label in ALERT_METRICS.items():
        limit_value = max(1, limits[metric])
        percent = values[metric] * 100 // limit_value
        if values[metric] >= limit_value:
            level = "exhausted"
            message = f"{label}已达到上限（{values[metric]}/{limit_value}），新的模型调用将被拒绝"
        elif percent >= config.alert_threshold_percent:
            level = "warning"
            message = f"{label}已达告警阈值 {config.alert_threshold_percent}%（{values[metric]}/{limit_value}）"
        else:
            continue
        inserted = db.execute(
            pg_insert(ModelLimitAlert)
            .values(
                id=uuid.uuid4(),
                day_key=day,
                level=level,
                metric=metric,
                threshold_percent=config.alert_threshold_percent,
                current_value=values[metric],
                limit_value=limit_value,
                message=message,
            )
            .on_conflict_do_nothing(constraint="uq_model_limit_alerts_day_level_metric")
        )
        if inserted.rowcount:
            write_audit(
                db,
                action="settings.limit_alert",
                resource_type="system_setting",
                resource_id="limits",
                detail={"level": level, "metric": metric, "current": values[metric], "limit": limit_value},
            )
    return list(
        db.scalars(
            select(ModelLimitAlert)
            .where(ModelLimitAlert.day_key == day)
            .order_by(ModelLimitAlert.created_at.desc())
        ).all()
    )


def _alert_payload(row: ModelLimitAlert) -> dict[str, Any]:
    return {
        "level": row.level,
        "metric": row.metric,
        "message": row.message,
        "thresholdPercent": row.threshold_percent,
        "currentValue": row.current_value,
        "limitValue": row.limit_value,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
    }


def _call_payload(row: ModelCallRecord) -> dict[str, Any]:
    return {
        "operationKey": row.operation_key,
        "attemptNo": row.attempt_no,
        "model": row.model,
        "promptVersion": row.prompt_version,
        "strategy": row.strategy,
        "inputVersion": row.input_version,
        "durationMs": row.duration_ms,
        "usage": row.usage or {},
        "result": row.result,
        "failureReason": row.failure_reason,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
    }


def recent_calls(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ModelCallRecord).order_by(ModelCallRecord.created_at.desc(), ModelCallRecord.attempt_no.desc()).limit(limit)
    ).all()
    return [_call_payload(row) for row in rows]


def limits_status(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """管理员配置页的限额与告警状态。"""
    config = limit_config(settings)
    alerts = refresh_alerts(db, settings)
    row = _counter(db, day_key(), GLOBAL_OPERATION_KEY)
    call_percent = min(100, row.used_calls * 100 // max(1, config.call_budget_per_day))
    token_percent = min(100, row.used_tokens * 100 // max(1, config.token_budget_per_day))
    active = [_alert_payload(item) for item in alerts]
    level = "exhausted" if any(item["level"] == "exhausted" for item in active) else (
        "warning" if any(item["level"] == "warning" for item in active) else "normal"
    )
    return {
        "config": {
            "maxCallsPerGeneration": config.max_calls_per_generation,
            "callBudgetPerDay": config.call_budget_per_day,
            "tokenBudgetPerDay": config.token_budget_per_day,
            "alertThresholdPercent": config.alert_threshold_percent,
        },
        "usage": {
            "day": day_key(),
            "usedCalls": row.used_calls,
            "usedTokens": row.used_tokens,
            "callPercent": call_percent,
            "tokenPercent": token_percent,
            "remainingCalls": max(0, config.call_budget_per_day - row.used_calls),
            "remainingTokens": max(0, config.token_budget_per_day - row.used_tokens),
        },
        "level": level,
        "alerts": active,
        "recentCalls": recent_calls(db),
    }


class GenerationCallMeter:
    """一次生成操作内单次模型调用的计量器（预留 + 记录）。"""

    def __init__(
        self,
        db: Session,
        *,
        operation_key: str,
        model: str,
        input_version: str,
        provider: Any = None,
        prompt_version: str = PROMPT_VERSION,
        strategy: str = STRATEGY,
    ) -> None:
        self.db = db
        self.operation_key = operation_key
        self.model = model
        self.input_version = input_version
        self.provider = provider
        self.prompt_version = prompt_version
        self.strategy = strategy

    def reserve(self) -> None:
        reserve_call(self.db, self.operation_key)

    def record(
        self,
        *,
        result: str,
        failure_reason: str | None = None,
        duration_ms: int = 0,
    ) -> None:
        usage = getattr(self.provider, "last_usage", None)
        record_call(
            self.db,
            operation_key=self.operation_key,
            model=self.model,
            prompt_version=self.prompt_version,
            strategy=self.strategy,
            input_version=self.input_version,
            duration_ms=duration_ms,
            usage=usage,
            result=result,
            failure_reason=failure_reason,
        )


def operation_call_count(db: Session, operation_key: str) -> int:
    return int(
        db.scalar(
            select(func.count()).select_from(ModelCallRecord).where(ModelCallRecord.operation_key == operation_key)
        )
        or 0
    )
