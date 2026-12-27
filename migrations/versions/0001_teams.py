# Initial Alembic migration (0001) creating the foundational teams table.
# Stores product team IDs, unique team names, active status, and creation timestamps.
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


# Create the teams table when upgrading to revision 0001.
def upgrade() -> None:
    op.create_table(
        "teams",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


# Drop the teams table when rolling back revision 0001.
def downgrade() -> None:
    op.drop_table("teams")
