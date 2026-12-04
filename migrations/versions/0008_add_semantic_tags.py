"""Semantic cache entry tags, for invalidation by tag (M4.5, REQ-SC-06)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "semantic_tags",
        sa.Column("entry_id", sa.Text(), nullable=False),
        sa.Column("tag", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("entry_id", "tag"),
    )
    op.create_index("ix_semantic_tags_tag", "semantic_tags", ["tag"])


def downgrade() -> None:
    op.drop_index("ix_semantic_tags_tag", table_name="semantic_tags")
    op.drop_table("semantic_tags")
