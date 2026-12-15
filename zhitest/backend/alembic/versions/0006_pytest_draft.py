"""persist pytest draft on case versions (US-07.2)

Revision ID: 0006_pytest_draft
Revises: 0005_management
Create Date: 2026-12-08

把 pytest 草稿与声明变量落到用例版本上，使审核门禁成为硬关卡：
此前门禁只能靠提交审核时随请求传入草稿，草稿不落库则无法保证"有问题的
用例一定被拦截"。存量用例两列为空（pytest_code 为 NULL、declared_variables
为空数组），行为与之前完全一致。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_pytest_draft"
down_revision: Union[str, Sequence[str], None] = "0005_management"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("test_case_versions", sa.Column("pytest_code", sa.Text(), nullable=True))
    op.add_column(
        "test_case_versions",
        sa.Column("declared_variables", sa.JSON(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    op.drop_column("test_case_versions", "declared_variables")
    op.drop_column("test_case_versions", "pytest_code")
