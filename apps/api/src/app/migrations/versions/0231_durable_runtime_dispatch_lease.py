"""Reserve durable runtime segment publication separately from execution."""
import sqlalchemy as sa
from alembic import op

revision = "0231"
down_revision = "0230"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("durable_runtime_segments", sa.Column("dispatch_lease_until", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("durable_runtime_segments", "dispatch_lease_until")
