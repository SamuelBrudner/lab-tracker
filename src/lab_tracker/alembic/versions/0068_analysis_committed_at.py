"""Remember when an analysis first became committed."""

import sqlalchemy as sa
from alembic import op

revision = "0068_analysis_committed_at"
down_revision = "0067_graph_draft_review_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("committed_at", sa.DateTime(timezone=True)))
    # Committing a staged analysis bumped updated_at. Older rows have no
    # separate timestamp, so freeze this estimate before any further edits.
    op.execute("UPDATE analyses SET committed_at = updated_at WHERE status = 'committed'")


def downgrade() -> None:
    op.drop_column("analyses", "committed_at")
