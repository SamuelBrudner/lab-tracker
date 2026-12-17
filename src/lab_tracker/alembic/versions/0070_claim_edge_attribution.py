"""Keep the last ownership change separate from a claim link's creation."""

import sqlalchemy as sa
from alembic import op

revision = "0070_claim_edge_attribution"
down_revision = "0069_create_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    moment = sa.DateTime(timezone=True)
    op.add_column("claim_edges", sa.Column("reassigned_at", moment))
    # Old audits have counts, but no link IDs. Use the latest possible
    # transfer for each recipient's links that already existed at that time.
    links = sa.table(
        "claim_edges",
        sa.column("created_by_user_id", sa.String),
        sa.column("created_at", moment),
        sa.column("reassigned_at", moment),
    )
    transfers = sa.table(
        "ownership_reassignments",
        sa.column("to_user_id", sa.String),
        sa.column("created_at", moment),
        sa.column("record_counts", sa.JSON),
    )
    last_transfer = (
        sa.select(sa.func.max(transfers.c.created_at))
        .where(
            transfers.c.to_user_id == links.c.created_by_user_id,
            transfers.c.created_at >= links.c.created_at,
            transfers.c.record_counts["claim_edges"].as_integer() > 0,
        )
        .scalar_subquery()
    )
    op.execute(links.update().values(reassigned_at=last_transfer))


def downgrade() -> None:
    op.drop_column("claim_edges", "reassigned_at")
