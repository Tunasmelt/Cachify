"""Semantic cache: hit/miss on requests and the response store (M4.4, ADR-021)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("semantic", sa.Text(), nullable=True))
        batch.add_column(sa.Column("similarity", sa.Float(), nullable=True))
    op.create_table(
        "semantic_responses",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("tenant_hash", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("upstream", sa.Text(), nullable=False),
        sa.Column("wire_format", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("embed_model", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_semantic_responses_expires_at", "semantic_responses", ["expires_at"])
    op.create_index("ix_semantic_responses_fingerprint", "semantic_responses", ["fingerprint"])


def downgrade() -> None:
    op.drop_index("ix_semantic_responses_fingerprint", table_name="semantic_responses")
    op.drop_index("ix_semantic_responses_expires_at", table_name="semantic_responses")
    op.drop_table("semantic_responses")
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("similarity")
        batch.drop_column("semantic")
