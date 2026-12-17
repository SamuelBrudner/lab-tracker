"""Remember successful dataset, analysis and session creates for safe retries."""

import sqlalchemy as sa
from alembic import op

revision = "0069_create_receipts"
down_revision = "0068_analysis_committed_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "create_receipts",
        sa.Column("capture_key", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(36),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("entity_id", sa.String(36), nullable=False),
    )
    op.create_index("ix_create_receipts_project_id", "create_receipts", ["project_id"])


def downgrade() -> None:
    op.drop_table("create_receipts")
