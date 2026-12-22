"""Add ingest_checkpoints

Revision ID: 018
Revises: 017
Create Date: 2026-12-21

One row per finished step (watch page, transcript) of an ingest that hasn't
completed yet, so a retry resumes instead of re-downloading and re-transcribing.
Deleted when the item is stored, or after `ingest_checkpoint_days`.

Hand-written (autogenerate is unreliable for this repo). No FTS/trigger changes.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "018"
down_revision: str | None = "017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ingest_checkpoints",
        sa.Column("source_type", sa.String(50), primary_key=True),
        sa.Column("source_id", sa.String(255), primary_key=True),
        sa.Column("step", sa.String(50), primary_key=True),
        sa.Column("data", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("ingest_checkpoints")
