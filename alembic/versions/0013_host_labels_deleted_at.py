"""Keep the row of a deleted host, marked, and let a caller label a host."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013_host_labels_deleted_at"
down_revision: str | None = "0012_idempotency_key_account"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("hosts", sa.Column("labels", _JSON, nullable=False, server_default="{}"))
    op.add_column("hosts", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_hosts_deleted_at", "hosts", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_hosts_deleted_at", table_name="hosts")
    op.drop_column("hosts", "deleted_at")
    op.drop_column("hosts", "labels")
