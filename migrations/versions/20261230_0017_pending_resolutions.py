"""Keep unmatched recovery timestamps for out-of-order Alertmanager notifications."""

import sqlalchemy as sa
from alembic import op

revision = "20261230_0017"
down_revision = "20261229_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pending_alert_resolutions",
        sa.Column("cycle_digest", sa.String(length=64), primary_key=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_pending_alert_resolutions_expires_at", "pending_alert_resolutions", ["expires_at"]
    )


def downgrade() -> None:
    op.drop_table("pending_alert_resolutions")
