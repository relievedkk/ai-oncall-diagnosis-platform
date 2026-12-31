"""Bounded attempt observations and versioned presentation silences."""

import sqlalchemy as sa
from alembic import op

revision = "20261229_0015"
down_revision = "20261229_0014"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "diagnosis_jobs",
        sa.Column("notification_count", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.add_column("diagnosis_jobs", sa.Column("last_notified_at", sa.DateTime(timezone=True)))
    op.add_column("diagnosis_jobs", sa.Column("execution_history", sa.JSON()))
    op.create_table(
        "alert_silences",
        sa.Column("service", sa.String(255), primary_key=True),
        sa.Column("alert_name", sa.String(255), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("actor_name", sa.String(255), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("alert_silences")
    for column in ("execution_history", "last_notified_at", "notification_count"):
        op.drop_column("diagnosis_jobs", column)
