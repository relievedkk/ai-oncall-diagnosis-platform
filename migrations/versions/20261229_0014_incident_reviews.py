"""Incident review revisions and observed diagnosis usage."""

import sqlalchemy as sa
from alembic import op

revision = "20261229_0014"
down_revision = "20261229_0013"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("metered_calls", "input_tokens", "output_tokens"):
        kind = sa.Integer() if name == "metered_calls" else sa.BigInteger()
        op.add_column("diagnosis_jobs", sa.Column(name, kind, nullable=False, server_default="0"))
    op.create_table(
        "incident_reviews",
        sa.Column(
            "diagnosis_id",
            sa.String(64),
            sa.ForeignKey("diagnosis_jobs.diagnosis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("published", sa.Boolean(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_name", sa.String(100), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("snapshot", sa.JSON()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_review_publication",
        "incident_reviews",
        ["diagnosis_id", "attempt", "published", "version"],
    )


def downgrade():
    op.drop_table("incident_reviews")
    for name in ("metered_calls", "input_tokens", "output_tokens"):
        op.drop_column("diagnosis_jobs", name)
