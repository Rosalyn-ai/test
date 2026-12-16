"""US-10.2 模型限额告警相关的持久化模型。

只保存计量、策略与结果元数据：不保存模型密钥、Prompt 正文、请求/响应正文。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModelCallRecord(Base):
    """一次模型调用的用量与结果记录。

    operation_key 标识「一个接口/源码目标的一次生成操作」，attempt_no 是该操作内
    的第几次调用；修正与传输重试共享这份操作级预算，最多 2 次（FR-COM-02）。
    """

    __tablename__ = "model_call_records"
    __table_args__ = (
        UniqueConstraint("operation_key", "attempt_no", name="uq_model_call_records_operation_attempt"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy: Mapped[str] = mapped_column(String(64), nullable=False)
    input_version: Mapped[str] = mapped_column(String(64), nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    usage: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    result: Mapped[str] = mapped_column(String(32), nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ModelBudgetCounter(Base):
    """按自然日与生成操作预留的调用次数 / Token 用量计数器。

    ``operation_key == GLOBAL_OPERATION_KEY`` 的行是当日全局预算行，
    预留时先对它加行锁，保证并发下也不会突破每日上限。
    """

    __tablename__ = "model_budget_counters"
    __table_args__ = (
        UniqueConstraint("day_key", "operation_key", name="uq_model_budget_counters_day_operation"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    used_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    used_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModelLimitAlert(Base):
    """接近或达到限额时产生的告警，按自然日、级别、指标去重。"""

    __tablename__ = "model_limit_alerts"
    __table_args__ = (
        UniqueConstraint("day_key", "level", "metric", name="uq_model_limit_alerts_day_level_metric"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    metric: Mapped[str] = mapped_column(String(32), nullable=False)
    threshold_percent: Mapped[int] = mapped_column(Integer, nullable=False)
    current_value: Mapped[int] = mapped_column(Integer, nullable=False)
    limit_value: Mapped[int] = mapped_column(Integer, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ModelConfigDraft(Base):
    """模型配置的未启用草稿。

    允许保存校验不通过的值（第 9 章「草稿 / 验证失败 / 可启用 / 已启用」），
    但只有校验通过并被显式启用时才写入 system_settings 并刷新运行时配置。
    api_key 复用 Fernet 加密结构 ``{"fernet_v1": ...}``，接口只回掩码。
    """

    __tablename__ = "model_config_drafts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    base_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    api_key: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="草稿")
    validation_errors: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
