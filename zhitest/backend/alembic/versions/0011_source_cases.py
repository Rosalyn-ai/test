"""Allow standalone source cases without an HTTP endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "0011_source_cases"
down_revision = "0010_merge_settings_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("test_cases", "endpoint_id", existing_type=sa.Uuid(), nullable=True)


def downgrade() -> None:
    op.alter_column("test_cases", "endpoint_id", existing_type=sa.Uuid(), nullable=False)
