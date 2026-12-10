"""Add mcp_connection_mode to tool_instances (adapter | direct)."""
import sqlalchemy as sa
from alembic import op

revision = "0224"
down_revision = "0223"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tool_instances",
        sa.Column(
            "mcp_connection_mode",
            sa.String(length=20),
            nullable=False,
            server_default="adapter",
            comment="MCP connection mode: adapter (platform shim + broker) | direct (native external MCP server)",
        ),
    )
    op.create_check_constraint(
        "ck_mcp_connection_mode",
        "tool_instances",
        "mcp_connection_mode IN ('adapter', 'direct')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_mcp_connection_mode", "tool_instances", type_="check")
    op.drop_column("tool_instances", "mcp_connection_mode")