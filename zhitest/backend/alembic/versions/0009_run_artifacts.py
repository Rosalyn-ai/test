"""Archive run evidence with a retention deadline."""

import sqlalchemy as sa
from alembic import op

revision = "0009_run_artifacts"
down_revision = "0008_source_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_evidence_archive",
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_run_evidence_archive_expires_at", "run_evidence_archive", ["expires_at"])


def downgrade() -> None:
    op.drop_table("run_evidence_archive")
