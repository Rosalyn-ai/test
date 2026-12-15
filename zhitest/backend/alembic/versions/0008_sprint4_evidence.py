"""sprint4: 可测目标树、行覆盖率、执行证据归档

Revision ID: 0008_sprint4_evidence
Revises: 0007_merge_sprint4
Create Date: 2026-11-26

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_sprint4_evidence"
down_revision: Union[str, Sequence[str], None] = "0007_merge_sprint4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The personal branch previously stored its JSON archive under this name.
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("run_artifacts"):
        columns = {column["name"] for column in inspector.get_columns("run_artifacts")}
        if columns == {"run_id", "expires_at", "payload"}:
            op.rename_table("run_artifacts", "run_evidence_archive")
            op.execute("ALTER TABLE run_evidence_archive RENAME CONSTRAINT run_artifacts_pkey TO run_evidence_archive_pkey")
            op.execute("ALTER INDEX ix_run_artifacts_expires_at RENAME TO ix_run_evidence_archive_expires_at")
    # US-08.3：执行行覆盖率采集结果
    op.add_column("test_runs", sa.Column("coverage", sa.JSON(), nullable=True))
    # US-06.2：可测目标树缓存
    op.add_column("projects", sa.Column("target_tree", sa.JSON(), nullable=True))
    # US-08.4：执行证据归档索引
    op.create_table(
        "run_artifacts",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("media_type", sa.String(64), nullable=False, server_default="application/json"),
        sa.Column("storage", sa.String(16), nullable=False, server_default="local"),
        sa.Column("object_key", sa.String(500), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("run_id", "kind", name="uq_run_artifacts_run_kind"),
    )
    op.create_index("ix_run_artifacts_run_id", "run_artifacts", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_run_artifacts_run_id", table_name="run_artifacts")
    op.drop_table("run_artifacts")
    op.drop_column("projects", "target_tree")
    op.drop_column("test_runs", "coverage")
