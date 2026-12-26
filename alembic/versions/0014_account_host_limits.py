"""Let a service account hold its own host limits per provider."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_account_host_limits"
down_revision: str | None = "0013_host_labels_deleted_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "service_accounts",
        sa.Column("host_limits", _JSON, nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("service_accounts", "host_limits")
