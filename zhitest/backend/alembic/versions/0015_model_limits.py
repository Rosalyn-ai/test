"""US-10.2：模型调用记录、限额告警与模型配置草稿。

Revision ID: 0015_model_limits
Revises: 0014_notifications
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_model_limits"
down_revision: Union[str, Sequence[str], None] = "0014_notifications"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 调用记录只保存计量与结果元数据，不保存密钥、Prompt 正文或响应正文。
    op.create_table(
        "model_call_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("operation_key", sa.String(length=128), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("strategy", sa.String(length=64), nullable=False),
        sa.Column("input_version", sa.String(length=64), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("result", sa.String(length=32), nullable=False),
        sa.Column("failure_reason", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("operation_key", "attempt_no", name="uq_model_call_records_operation_attempt"),
    )
    op.create_index(op.f("ix_model_call_records_operation_key"), "model_call_records", ["operation_key"], unique=False)

    # 按「自然日 + 生成操作」预留调用次数，行锁保证并发下不会突破限额。
    op.create_table(
        "model_budget_counters",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("day_key", sa.String(length=10), nullable=False),
        sa.Column("operation_key", sa.String(length=128), nullable=False),
        sa.Column("used_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("used_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("day_key", "operation_key", name="uq_model_budget_counters_day_operation"),
    )

    # 阈值告警按「自然日 + 级别 + 指标」去重，重复读取不会重复告警。
    op.create_table(
        "model_limit_alerts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("day_key", sa.String(length=10), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("metric", sa.String(length=32), nullable=False),
        sa.Column("threshold_percent", sa.Integer(), nullable=False),
        sa.Column("current_value", sa.Integer(), nullable=False),
        sa.Column("limit_value", sa.Integer(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("day_key", "level", "metric", name="uq_model_limit_alerts_day_level_metric"),
    )

    # 模型配置允许先保存未启用的草稿；密钥沿用 Fernet 加密后的 JSON 结构。
    op.create_table(
        "model_config_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("model", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("api_key", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="草稿"),
        sa.Column("validation_errors", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )


def downgrade() -> None:
    op.drop_table("model_config_drafts")
    op.drop_table("model_limit_alerts")
    op.drop_table("model_budget_counters")
    op.drop_index(op.f("ix_model_call_records_operation_key"), table_name="model_call_records")
    op.drop_table("model_call_records")
