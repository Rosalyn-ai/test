"""US-01.3：项目软删除（deleted_at），支持归档/恢复与生命周期清理。

Revision ID: 0016_project_lifecycle
Revises: 0015_model_limits
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016_project_lifecycle"
down_revision: Union[str, Sequence[str], None] = "0015_model_limits"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_projects_deleted_at", "projects", ["deleted_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_projects_deleted_at", table_name="projects")
    op.drop_column("projects", "deleted_at")
