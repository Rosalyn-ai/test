"""Store the detection guidance used by a queued generation task."""

import sqlalchemy as sa
from alembic import op

revision = "0012_generation_guidance"
down_revision = "0011_source_cases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("generation_tasks", sa.Column("detection_guidance", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("generation_tasks", "detection_guidance")
