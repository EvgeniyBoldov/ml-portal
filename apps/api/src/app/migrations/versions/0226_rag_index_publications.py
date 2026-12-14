"""Track the published revision of each physical RAG index binding."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0226"
down_revision = "0225"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rag_index_publications",
        sa.Column("document_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("ragdocuments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("collection_name", sa.Text(), primary_key=True),
        sa.Column("publication_id", postgresql.UUID(as_uuid=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("rag_index_publications")
