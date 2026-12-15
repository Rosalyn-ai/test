"""Join the system settings and personal evidence migration branches."""

revision = "0010_merge_settings_evidence"
down_revision = ("0009_system_settings", "0009_run_artifacts")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
