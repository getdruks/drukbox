import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from host_secrets import catalog
from host_secrets.schemas import SECRET_NAME_PATTERN, SecretEntry
from providers import environment
from providers.capabilities import Egress

RESERVED_HOST_ENV_KEYS = frozenset({"TAILSCALE_AUTHKEY"})
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _expires_at_must_be_future_and_tz_aware(expires_at: datetime | None) -> datetime | None:
    if expires_at:
        if not expires_at.tzinfo:
            raise ValueError("expires_at must include a timezone offset")
        if expires_at <= datetime.now(UTC):
            raise ValueError("expires_at must be in the future")
    return expires_at


ExpiresAt = Annotated[datetime | None, AfterValidator(_expires_at_must_be_future_and_tz_aware)]
Label = Annotated[str, StringConstraints(max_length=255)]


class ServiceCreate(BaseModel):
    command: list[Annotated[str, StringConstraints(min_length=1)]] = Field(
        min_length=1, description="The command that the container runs."
    )
    port: int = Field(
        ge=1, le=65535, description="The TCP port that the command listens on in the container."
    )
    health_path: str = Field(
        # A path only: httpx refuses a query, a fragment and a control character.
        pattern=r"^/[\x21\x22\x24-\x3e\x40-\x7e]*$",
        description="A GET to this path answers 200 when the service is ready.",
    )


class HostCreate(BaseModel):
    image: str | None = None
    template: uuid.UUID | None = Field(
        default=None,
        description="Template ID to fork from. A request names an image or a template, not both.",
    )
    # Before ``env``: the validator of ``env`` reads it.
    service: ServiceCreate | None = Field(
        default=None,
        description=(
            "The host runs this command and has no sshd. It names an `image`. Only the "
            "docker provider offers it, and such a host cannot have public egress. Its "
            "image installs the certificate of the secrets proxy when the host holds "
            "`secrets`. Read where the port is published at `/hosts/{id}/service`."
        ),
    )
    env: dict[str, str] = Field(default_factory=dict)
    labels: dict[Label, Label] = Field(
        default_factory=dict,
        max_length=16,
        description=(
            "What the caller says about the host, such as what it is for. Drukbox "
            "reads none, and returns them only with the deleted host."
        ),
    )
    secrets: dict[str, SecretEntry] = Field(
        default_factory=dict,
        description=(
            "Secrets the sandbox reaches through the secrets exchange, keyed by "
            "service handle. The sandbox receives a placeholder per entry, never the value."
        ),
    )
    expires_at: ExpiresAt = None
    provider: str | None = Field(
        default=None,
        description="VM provider to provision on. Omit to use the service default.",
    )
    instance_type: str | None = Field(
        default=None,
        description=(
            "Provider-native instance size, e.g. AWS `t3.xlarge` or Hetzner "
            "`cx33`. Omit to use the provider's configured default."
        ),
    )
    disk_gb: int | None = Field(
        default=None,
        ge=1,
        description="Root disk size in GB. Omit to use the provider's configured default.",
    )
    cpu: int | None = Field(
        default=None,
        ge=1,
        description="Number of vCPUs. Omit to use the provider's default size.",
    )
    memory_gb: int | None = Field(
        default=None,
        ge=1,
        description="Memory in GB. Omit to use the provider's default size.",
    )
    egress: Egress = Field(
        default=Egress.ALL,
        description=(
            "`public`: the host reaches public addresses only. Only the docker provider "
            "offers it, and such a host cannot hold `secrets`."
        ),
    )

    @field_validator("image", "instance_type")
    @classmethod
    def reject_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and not value.strip():  # ast-grep-ignore: rule-2
            raise ValueError(f"{info.field_name} must not be blank")
        return value

    @field_validator("secrets")
    @classmethod
    def reject_unknown_secret_services(
        cls, secrets: dict[str, SecretEntry]
    ) -> dict[str, SecretEntry]:
        variables: dict[str, str] = {}
        for name, registration in secrets.items():
            if not re.fullmatch(SECRET_NAME_PATTERN, name):
                raise ValueError(f"invalid secret service name {name!r}")
            if not registration.host and name not in catalog.CATALOG:
                raise ValueError(f"unknown secret service {name!r}")
            # Two entries that resolve to one service would overwrite each other's variable.
            variable = catalog.service(name, registration.to_storage()).auth_variable
            if variable in variables:
                raise ValueError(
                    f"secret services {variables[variable]!r} and {name!r} share the "
                    f"variable {variable}"
                )
            variables[variable] = name
        return secrets

    @field_validator("env")
    @classmethod
    def reject_reserved_env_keys(cls, env: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        # Enforce valid env-var-name keys before the reserved-name match: a key
        # like "TAILSCALE_AUTHKEY=x" or "DRUKBOX_AUTHORIZED_KEY " would slip past
        # the exact-name check, then a provider's env-file/shell export parses it
        # back into the reserved name it was meant to protect.
        if bad_keys := sorted(key for key in env if not _ENV_KEY_RE.fullmatch(key)):
            raise ValueError(
                f"env keys must be valid environment variable names: {', '.join(bad_keys)}"
            )
        reserved_keys = sorted(RESERVED_HOST_ENV_KEYS.intersection(env))
        if reserved_keys:
            raise ValueError(f"reserved env keys are not allowed: {', '.join(reserved_keys)}")
        # One env rule for every provider. get_persist raises for any entry that pam_env,
        # which reads /etc/environment, would change or drop. The env of a service is the
        # environment of its container, which no file holds.
        if not info.data.get("service"):
            environment.get_persist(env)
        return env

    @model_validator(mode="after")
    def reject_image_with_template(self) -> Self:
        if self.image and self.template:
            raise ValueError("provide an image or a template, not both")
        return self

    @model_validator(mode="after")
    def require_an_image_for_a_service(self) -> Self:
        # The default image of a provider and a template run sshd and no service.
        if self.service and not self.image:
            raise ValueError("a host that runs a service names an image")
        return self


class HostOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    service_account: str | None
    status: str
    provider: str
    image: str
    instance_type: str | None
    disk_gb: int | None
    egress: Egress
    external_ssh_host: str
    external_ssh_port: int
    ssh_username: str
    internal_ssh_host: str | None
    known_hosts: str
    tailscale_device_id: str | None
    private_key: str | None
    last_error: str
    created_at: datetime
    updated_at: datetime
    activated_at: datetime | None
    expires_at: datetime | None


class ServiceOut(ServiceCreate):
    """The service of a host and where its port is published. Its own shape, for the
    reason of ``DeletedHostOut``: a field added to ``HostOut`` breaks each client that
    builds its host record from the response."""

    http_host: str | None
    http_port: int | None


class DeletedHostOut(BaseModel):
    """What a deleted host was and how long it ran. Its own shape: a field added to
    ``HostOut`` breaks each client that builds its host record from the response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    service_account: str | None
    provider: str
    labels: dict[str, str]
    instance_type: str | None
    cpu: int | None
    memory_gb: int | None
    created_at: datetime
    activated_at: datetime | None
    claimed_at: datetime | None
    deleted_at: datetime
