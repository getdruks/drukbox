"""Give each service account its own idempotency keys."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_idempotency_key_account"
down_revision: str | None = "0011_host_egress"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRIMARY_KEY = "idempotency_keys_pkey"


def set_primary_key(columns: list[str]) -> None:
    # SQLite gave the first primary key no name. The convention gives it the
    # name that Postgres chose.
    with op.batch_alter_table(
        "idempotency_keys", naming_convention={"pk": "%(table_name)s_pkey"}
    ) as idempotency_keys:
        idempotency_keys.drop_constraint(PRIMARY_KEY, type_="primary")
        idempotency_keys.create_primary_key(PRIMARY_KEY, columns)


def upgrade() -> None:
    op.add_column("idempotency_keys", sa.Column("service_account", sa.String(64)))
    # A key belongs to the account that holds its host. A key whose host has
    # no account has no caller to answer.
    op.execute(
        sa.text(
            "UPDATE idempotency_keys SET service_account = "
            "(SELECT service_account FROM hosts WHERE hosts.id = idempotency_keys.host_id)"
        )
    )
    op.execute(sa.text("DELETE FROM idempotency_keys WHERE service_account IS NULL"))
    with op.batch_alter_table("idempotency_keys") as idempotency_keys:
        idempotency_keys.alter_column(
            "service_account", existing_type=sa.String(64), nullable=False
        )
    set_primary_key(["service_account", "key"])


def downgrade() -> None:
    # One key column cannot hold the same key for two accounts.
    op.execute(
        sa.text(
            "DELETE FROM idempotency_keys WHERE EXISTS ("
            "SELECT 1 FROM idempotency_keys AS other "
            "WHERE other.key = idempotency_keys.key "
            "AND other.service_account < idempotency_keys.service_account)"
        )
    )
    set_primary_key(["key"])
    op.drop_column("idempotency_keys", "service_account")
