"""Persist pending collection readiness refreshes alongside document changes."""
import sqlalchemy as sa
from alembic import op

revision = "0232"
down_revision = "0231"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rag_projection_requests",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("collection_id", sa.Uuid(), nullable=False, index=True),
    )


def downgrade() -> None:
    op.drop_table("rag_projection_requests")
