"""Record where a host's own connections may go."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_host_egress"
down_revision: str | None = "0010_host_cpu_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hosts",
        sa.Column("egress", sa.String(length=16), nullable=False, server_default="all"),
    )


def downgrade() -> None:
    op.drop_column("hosts", "egress")
