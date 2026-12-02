"""Add integration token metadata and integration RBAC subjects."""
import sqlalchemy as sa
from alembic import op

revision = "0222"
down_revision = "0221"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assignment_integrations", sa.Column("runtime_user_id", sa.Uuid()))
    op.create_foreign_key("fk_assignment_integration_runtime_user", "assignment_integrations", "users",
                          ["runtime_user_id"], ["id"], ondelete="RESTRICT")
    op.create_unique_constraint("uq_assignment_integration_runtime_user", "assignment_integrations", ["runtime_user_id"])
    op.add_column("assignment_integration_tokens", sa.Column("description", sa.Text(), nullable=False, server_default=""))
    op.add_column("assignment_integration_tokens", sa.Column("requested_by", sa.String(255), nullable=False, server_default=""))
    op.add_column("rbac_rules", sa.Column("owner_integration_id", sa.Uuid()))
    op.create_foreign_key("fk_rbac_rule_integration", "rbac_rules", "assignment_integrations",
                          ["owner_integration_id"], ["id"], ondelete="CASCADE")
    op.create_index("uq_rbac_rule_integration_resource", "rbac_rules",
                    ["owner_integration_id", "resource_type", "resource_id"], unique=True,
                    postgresql_where=sa.text("owner_integration_id IS NOT NULL"))
    op.drop_constraint("ck_rbac_rule_level", "rbac_rules", type_="check")
    op.drop_constraint("ck_rbac_rule_single_owner", "rbac_rules", type_="check")
    op.create_check_constraint("ck_rbac_rule_level", "rbac_rules", "level IN ('platform', 'tenant', 'user', 'integration')")
    op.create_check_constraint("ck_rbac_rule_single_owner", "rbac_rules",
                               "(owner_platform::int + (owner_user_id IS NOT NULL)::int + "
                               "(owner_tenant_id IS NOT NULL)::int + (owner_integration_id IS NOT NULL)::int) = 1")


def downgrade() -> None:
    op.execute("DELETE FROM rbac_rules WHERE level = 'integration'")
    op.drop_constraint("ck_rbac_rule_single_owner", "rbac_rules", type_="check")
    op.drop_constraint("ck_rbac_rule_level", "rbac_rules", type_="check")
    op.drop_index("uq_rbac_rule_integration_resource", table_name="rbac_rules")
    op.drop_column("rbac_rules", "owner_integration_id")
    op.create_check_constraint("ck_rbac_rule_level", "rbac_rules", "level IN ('platform', 'tenant', 'user')")
    op.create_check_constraint("ck_rbac_rule_single_owner", "rbac_rules",
                               "(owner_platform::int + (owner_user_id IS NOT NULL)::int + "
                               "(owner_tenant_id IS NOT NULL)::int) = 1")
    op.drop_column("assignment_integration_tokens", "requested_by")
    op.drop_column("assignment_integration_tokens", "description")
    op.drop_column("assignment_integrations", "runtime_user_id")
