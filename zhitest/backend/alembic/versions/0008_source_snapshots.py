"""Store validated source archives by project and content digest."""

import sqlalchemy as sa
from alembic import op

revision = "0008_source_snapshots"
down_revision = "0007_merge_sprint4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_snapshots",
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("archive", sa.LargeBinary(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("unpacked_bytes", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("source_snapshots")
