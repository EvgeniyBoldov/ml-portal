"""Run-scoped A2A credential overrides store."""
import sqlalchemy as sa
from alembic import op

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_credentials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("a2a_key", sa.String(length=64), nullable=False),
        sa.Column("source_slug", sa.String(length=255), nullable=False),
        sa.Column("auth_type", sa.String(length=50), nullable=False),
        sa.Column("encrypted_payload", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("a2a_key", "source_slug", name="uq_run_credentials_key_source"),
    )
    op.create_index("ix_run_credentials_a2a_key", "run_credentials", ["a2a_key"])


def downgrade() -> None:
    op.drop_index("ix_run_credentials_a2a_key", table_name="run_credentials")
    op.drop_table("run_credentials")
