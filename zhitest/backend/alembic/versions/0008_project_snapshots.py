"""project_snapshots: US-06.1 不可变快照

Revision ID: 0008_project_snapshots
Revises: 0007_merge_sprint4

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_project_snapshots"
down_revision: Union[str, Sequence[str], None] = "0007_merge_sprint4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "project_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("original_name", sa.String(255), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("total_bytes", sa.Integer(), nullable=False),
        sa.Column("compressed_bytes", sa.Integer(), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("tree", sa.JSON(), nullable=False),
        sa.Column("storage_path", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
    )
    op.create_index("ix_project_snapshots_project_id", "project_snapshots", ["project_id"])
    op.create_index("ix_project_snapshots_owner_id", "project_snapshots", ["owner_id"])
    op.create_index("ix_project_snapshots_digest", "project_snapshots", ["digest"])


def downgrade() -> None:
    op.drop_index("ix_project_snapshots_digest", table_name="project_snapshots")
    op.drop_index("ix_project_snapshots_owner_id", table_name="project_snapshots")
    op.drop_index("ix_project_snapshots_project_id", table_name="project_snapshots")
    op.drop_table("project_snapshots")
