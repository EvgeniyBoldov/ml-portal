"""Enable A2A agent launches and detach inbound tokens from tool instances."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0221"
down_revision = "0220"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("execution_modes", postgresql.ARRAY(sa.Text())))
    op.create_check_constraint(
        "ck_agents_execution_modes", "agents",
        "execution_modes IN (ARRAY['runtime'], ARRAY['a2a'], ARRAY['runtime','a2a'])",
    )
    op.add_column("shadow_invocations", sa.Column("a2a_key", sa.String(64)))
    op.add_column("shadow_invocations", sa.Column("a2a_context", postgresql.JSONB()))
    op.create_unique_constraint("uq_shadow_invocations_a2a_key", "shadow_invocations", ["a2a_key"])
    op.drop_index("ix_assignment_integrations_connector_id", table_name="assignment_integrations")
    op.drop_column("assignment_integrations", "connector_id")


def downgrade() -> None:
    op.add_column("assignment_integrations", sa.Column("connector_id", sa.Uuid()))
    op.create_foreign_key(
        "assignment_integrations_connector_id_fkey", "assignment_integrations", "tool_instances",
        ["connector_id"], ["id"], ondelete="RESTRICT",
    )
    op.create_index("ix_assignment_integrations_connector_id", "assignment_integrations", ["connector_id"])
    op.drop_constraint("uq_shadow_invocations_a2a_key", "shadow_invocations", type_="unique")
    op.drop_column("shadow_invocations", "a2a_context")
    op.drop_column("shadow_invocations", "a2a_key")
    op.drop_constraint("ck_agents_execution_modes", "agents", type_="check")
    op.drop_column("agents", "execution_modes")
