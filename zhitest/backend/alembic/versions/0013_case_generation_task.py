"""Link generated cases to their originating generation task."""

import sqlalchemy as sa
from alembic import op

revision = "0013_case_generation_task"
down_revision = "0012_generation_guidance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("test_cases", sa.Column("generation_task_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_test_cases_generation_task",
        "test_cases", "generation_tasks", ["generation_task_id"], ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_test_cases_generation_task", "test_cases", type_="foreignkey")
    op.drop_column("test_cases", "generation_task_id")
