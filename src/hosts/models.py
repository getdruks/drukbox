import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    ColumnElement,
    DateTime,
    ForeignKey,
    String,
    Text,
    TypeDecorator,
    Uuid,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_encrypted_field import EncryptedJsonField, SecretsMapping
from uuid6 import uuid7

from core.database import Base
from providers.capabilities import Egress

# Use JSONB on Postgres (indexable, binary storage); fall back to JSON
# (TEXT-backed) on SQLite and other dialects so the OSS quickstart works
# without Postgres.
_JSONType = JSON().with_variant(JSONB(), "postgresql")


class _UTCDateTime(TypeDecorator[datetime]):
    """DateTime that always reads back as a UTC-aware datetime.

    SQLite's DateTime(timezone=True) round-trips as a tz-naive datetime,
    which breaks any caller that does arithmetic with tz-aware datetimes
    (the rest of the codebase). This decorator normalizes aware values to UTC
    on write and re-attaches UTC on read, so a non-UTC offset can't be
    reinterpreted as UTC and callers see the same shape regardless of backend.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value and value.tzinfo:
            # SQLite drops the offset, so store the equivalent UTC instant —
            # otherwise 00:00-08:00 reads back as 00:00Z, not 08:00Z.
            return value.astimezone(UTC)
        return value

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value and not value.tzinfo:
            return value.replace(tzinfo=UTC)
        return value


UTCDateTime = _UTCDateTime()

_HOST_NAME_PREFIX = "sb-"
# 48 random bits from the tail of the UUIDv7. Its leading bits are a millisecond
# timestamp, so they repeat between concurrent creates.
_HOST_NAME_UID_CHARS = 12


class HostStatus(StrEnum):
    PROVISIONING = "provisioning"
    CREATING_NETWORK = "creating_network"
    CREATING_VM = "creating_vm"
    BOOTSTRAPPING = "bootstrapping"  # VM created; waiting for Tailscale discovery + ssh-keyscan.
    ACTIVE = "active"
    ERROR = "error"


class Host(Base):
    __tablename__ = "hosts"
    # Allow non-Mapped[] annotations on this class (we use it for
    # `private_key`, a transient per-instance attribute that must never
    # be persisted). Without this flag SQLAlchemy 2.0's annotated
    # declarative mapper rejects plain annotations.
    __allow_unmapped__ = True

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid7)
    env: Mapped[dict[str, str]] = mapped_column(_JSONType, default=dict)
    # What the caller says about the host. Drukbox stores the labels and reads none.
    labels: Mapped[dict[str, str]] = mapped_column(_JSONType, default=dict)
    secrets: Mapped[SecretsMapping] = EncryptedJsonField()
    # The host started with the variables of the secrets proxy, so it can get a
    # secret after its start.
    accepts_secrets: Mapped[bool] = mapped_column(default=False, server_default=false())
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    service_account: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default=HostStatus.PROVISIONING.value)
    provider: Mapped[str] = mapped_column(String(20), default="exe")
    image: Mapped[str] = mapped_column(Text)
    # Per-request sizing, provider-native values (EC2 instance type, Hetzner
    # server type). NULL means the provider's configured default size.
    instance_type: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    disk_gb: Mapped[int | None] = mapped_column(nullable=True, default=None)
    # Per-request size in vCPUs and GB of memory. NULL leaves it to the provider.
    cpu: Mapped[int | None] = mapped_column(nullable=True, default=None)
    memory_gb: Mapped[int | None] = mapped_column(nullable=True, default=None)
    egress: Mapped[str] = mapped_column(String(16), default=Egress.ALL.value)
    # The command, the port and the health path of a host that runs a service. NULL
    # for a host that a caller reaches over SSH.
    service: Mapped[dict[str, Any] | None] = mapped_column(_JSONType, nullable=True, default=None)
    # Where the port of the service is published, once its container started.
    http_host: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    http_port: Mapped[int | None] = mapped_column(nullable=True, default=None)
    # Reachable SSH addresses. Both populated when Tailscale is enabled
    # (internal = MagicDNS name, external = provider-given address); only
    # external_ssh_host is populated when Tailscale is disabled. The
    # internal path is always reached on port 22 by Tailscale convention,
    # so no internal_ssh_port column.
    external_ssh_host: Mapped[str] = mapped_column(Text, default="")
    external_ssh_port: Mapped[int] = mapped_column(default=22)
    ssh_username: Mapped[str] = mapped_column(Text, default="")
    # The public half of the per-host keypair. The gateway authenticates
    # callers against it. The private half is returned once and never stored.
    public_key: Mapped[str] = mapped_column(Text, default="")
    internal_ssh_host: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    known_hosts: Mapped[str] = mapped_column(Text, default="")
    tailscale_device_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    activated_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
        default=None,
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
        default=None,
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
        default=None,
    )
    # True only for hosts the pool maintainer warmed. Demand-provisioned hosts
    # are False so pool claim/count/shed never hand out or delete a caller-owned
    # sandbox — both kinds start with claimed_at NULL, so claimed_at alone can't
    # tell them apart.
    pool_member: Mapped[bool] = mapped_column(default=False)
    last_error: Mapped[str] = mapped_column(Text, default="")
    # A delete marks the row and keeps it, so that a caller can read how long the host
    # ran. The janitor removes the row HOST_DELETED_RETENTION_DAYS later.
    deleted_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True, default=None, index=True
    )
    private_key: str | None = None

    @hybrid_property
    def is_active(self) -> bool:
        return not self.deleted_at

    @is_active.inplace.expression
    @classmethod
    def _is_active(cls) -> ColumnElement[bool]:
        return cls.deleted_at.is_(None)

    @classmethod
    def build_name(cls, host_id: uuid.UUID) -> str:
        return f"{_HOST_NAME_PREFIX}{host_id.hex[-_HOST_NAME_UID_CHARS:]}"


class IdempotencyKey(Base):
    """Maps a service account's Idempotency-Key headers to the host each created.

    A key whose host is deleted is stale: a retry with the same key after the
    host has been torn down starts fresh.
    """

    __tablename__ = "idempotency_keys"

    service_account: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    host_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("hosts.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
