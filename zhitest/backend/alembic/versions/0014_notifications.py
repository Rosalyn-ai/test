"""Project-scoped notifications and per-user quiet hours."""

import sqlalchemy as sa
from alembic import op

revision = "0014_notifications"
down_revision = "0013_case_generation_task"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("quiet_hours", sa.JSON(), nullable=True))
    op.add_column("notifications", sa.Column("project_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_notifications_project", "notifications", "projects", ["project_id"], ["id"], ondelete="CASCADE")
    op.add_column("notifications", sa.Column("target_id", sa.Uuid(), nullable=True))
    op.add_column("notifications", sa.Column("kind", sa.String(20), nullable=True))
    op.add_column("notifications", sa.Column("deliver_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notifications", sa.Column("event_count", sa.Integer(), nullable=False, server_default="1"))


def downgrade() -> None:
    op.drop_constraint("fk_notifications_project", "notifications", type_="foreignkey")
    for name in ("event_count", "deliver_at", "kind", "target_id", "project_id"):
        op.drop_column("notifications", name)
    op.drop_column("users", "quiet_hours")
