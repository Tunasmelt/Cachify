"""Add diagnosis to requests and the bust_events table (M3.2, ADR-018)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("diagnosis", sa.Text(), nullable=True))
    op.create_table(
        "bust_events",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("segment_idx", sa.Integer(), nullable=True),
        sa.Column("diagnosis", sa.Text(), nullable=False),
        sa.Column("diff_excerpt", sa.Text(), nullable=True),
        sa.Column("est_tokens_lost", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bust_events_request_id", "bust_events", ["request_id"])
    op.create_index("ix_bust_events_created_at", "bust_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_bust_events_created_at", table_name="bust_events")
    op.drop_index("ix_bust_events_request_id", table_name="bust_events")
    op.drop_table("bust_events")
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("diagnosis")
