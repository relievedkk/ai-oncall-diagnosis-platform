"""Persist append-only operator handoffs separately from automated job execution."""

import sqlalchemy as sa
from alembic import op

revision = "20261229_0013"
down_revision = "20261026_0012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "diagnosis_handoff_events",
        sa.Column(
            "diagnosis_id",
            sa.String(64),
            sa.ForeignKey("diagnosis_jobs.diagnosis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_name", sa.String(100), nullable=False),
        sa.Column("assignee_id", sa.BigInteger()),
        sa.Column("assignee_name", sa.String(100)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("note", sa.String(1000)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade():
    op.drop_table("diagnosis_handoff_events")
