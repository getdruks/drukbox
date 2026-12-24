"""Let a host run a service: one command with one HTTP port."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_host_service"
down_revision: str | None = "0013_host_labels_deleted_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("hosts", sa.Column("service", _JSON, nullable=True))
    op.add_column("hosts", sa.Column("http_host", sa.Text(), nullable=True))
    op.add_column("hosts", sa.Column("http_port", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("hosts", "http_port")
    op.drop_column("hosts", "http_host")
    op.drop_column("hosts", "service")
