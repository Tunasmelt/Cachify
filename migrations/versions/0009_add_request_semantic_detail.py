"""Per-request semantic detail for the admin API (M5.1, REQ-OBS-01, REQ-OBS-02).

``fingerprint`` lets an operator invalidate by it; ``semantic_entry_id`` and the saved token
counts are set on semantic hits only (the tokens the original call used, so not spent again).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.add_column(sa.Column("fingerprint", sa.Text(), nullable=True))
        batch.add_column(sa.Column("semantic_entry_id", sa.Text(), nullable=True))
        batch.add_column(sa.Column("saved_input_tokens", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("saved_output_tokens", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("saved_output_tokens")
        batch.drop_column("saved_input_tokens")
        batch.drop_column("semantic_entry_id")
        batch.drop_column("fingerprint")
