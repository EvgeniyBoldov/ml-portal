"""Record the canonical chunks artifact covered by each RAG publication."""
import sqlalchemy as sa
from alembic import op

revision = "0228"
down_revision = "0227"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rag_index_publications", sa.Column("chunks_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("rag_index_publications", "chunks_key")
