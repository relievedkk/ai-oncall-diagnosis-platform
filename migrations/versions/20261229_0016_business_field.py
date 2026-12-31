"""Source provenance, review adjudication and immutable benchmark cohorts."""

import sqlalchemy as sa
from alembic import op

revision = "20261229_0016"
down_revision = "20261229_0015"
branch_labels = None
depends_on = None


def _audit_columns():
    return (
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def upgrade():
    op.add_column("diagnosis_evidence", sa.Column("attempt", sa.Integer()))
    for name, size in (("source", 64), ("environment", 16), ("revision", 64)):
        op.add_column("diagnosis_jobs", sa.Column(f"ingest_{name}", sa.String(size)))
    op.create_index("ix_diagnosis_ingest_time", "diagnosis_jobs", ["ingest_source", "created_at"])
    op.add_column(
        "alert_silences", sa.Column("origin", sa.String(64), nullable=False, server_default="")
    )
    op.create_table(
        "field_decisions",
        sa.Column(
            "diagnosis_id",
            sa.String(64),
            sa.ForeignKey("diagnosis_jobs.diagnosis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("review_version", sa.Integer(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("incident_key", sa.String(80)),
        sa.Column("actor_name", sa.String(100), nullable=False),
        *_audit_columns(),
    )
    op.create_table(
        "field_batches",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("service", sa.String(255), nullable=False),
        sa.Column("roster", sa.JSON(), nullable=False),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        *_audit_columns(),
    )
    op.create_table(
        "field_runs",
        sa.Column("batch_id", sa.String(32), sa.ForeignKey("field_batches.id"), primary_key=True),
        sa.Column("release", sa.String(64), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        *_audit_columns(),
    )


def downgrade():
    op.drop_column("diagnosis_evidence", "attempt")
    for table in ("field_runs", "field_batches", "field_decisions"):
        op.drop_table(table)
    # A scoped decision must never become an old, deployment-wide silence.
    op.execute("DELETE FROM alert_silences WHERE origin <> ''")
    op.drop_column("alert_silences", "origin")
    op.drop_index("ix_diagnosis_ingest_time", table_name="diagnosis_jobs")
    for name in ("ingest_revision", "ingest_environment", "ingest_source"):
        op.drop_column("diagnosis_jobs", name)
