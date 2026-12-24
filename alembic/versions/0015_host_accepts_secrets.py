"""Let a host say at its start that it takes secrets later."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_host_accepts_secrets"
down_revision: str | None = "0014_host_service"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hosts",
        sa.Column("accepts_secrets", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("hosts", "accepts_secrets")
