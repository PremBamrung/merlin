"""Add youtube_comments.is_hearted + youtube_metadata.comment_count

Revision ID: 017
Revises: 016
Create Date: 2026-12-09

- `youtube_comments.is_hearted` — the creator ♥-ed the comment (yt-dlp's
  `is_favorited`). Shown as a signal in the "What Viewers Say" summary section,
  and stored so a re-summarise from stored comments keeps it.
- `youtube_metadata.comment_count` — the video's total comment count from the
  watch page (NULL = unknown), for the section's "top 20 of 1.2k comments"
  footer.

Hand-written (autogenerate is unreliable for this repo). Plain ADD COLUMN, no
FTS/trigger changes.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("youtube_comments") as batch:
        batch.add_column(
            sa.Column(
                "is_hearted", sa.Boolean, nullable=False, server_default=sa.false()
            )
        )
    with op.batch_alter_table("youtube_metadata") as batch:
        batch.add_column(sa.Column("comment_count", sa.Integer, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("youtube_metadata") as batch:
        batch.drop_column("comment_count")
    with op.batch_alter_table("youtube_comments") as batch:
        batch.drop_column("is_hearted")
