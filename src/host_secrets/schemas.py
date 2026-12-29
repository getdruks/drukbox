import re
from typing import Annotated, Any, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from host_secrets import catalog

HOST_PATTERN = (
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
SECRET_NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
# The digits are limited so that now plus the interval is always a valid date.
REFRESH_PATTERN = r"^[1-9][0-9]{0,6}[smh]$|^[1-9][0-9]{0,5}d$"


def refuse_unprintable(value: SecretStr) -> SecretStr:
    secret = value.get_secret_value()
    if not (secret.isascii() and secret.isprintable()):
        raise ValueError("a secret goes into an HTTP header, so it must be printable ASCII")
    return value


SecretValue = Annotated[SecretStr, Field(min_length=1), AfterValidator(refuse_unprintable)]
HeaderPrefix = Annotated[str, StringConstraints(pattern=r"^[ -~]*$")]
HeaderName = Annotated[str, StringConstraints(pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")]
EnvironmentVariable = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class SecretIssuer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    headers: dict[HeaderName, SecretValue] = Field(min_length=1)
    refresh: str = Field(pattern=REFRESH_PATTERN)

    @field_validator("url")
    @classmethod
    def refuse_secrets_in_url(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password:
            raise ValueError("issuer URL must not contain credentials")
        if url.fragment:
            raise ValueError("issuer URL must not contain a fragment")
        return url

    def to_storage(self) -> dict[str, Any]:
        return {
            "url": str(self.url),
            "headers": {name: value.get_secret_value() for name, value in self.headers.items()},
            "refresh": self.refresh,
        }


class SecretEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str | None = Field(default=None, max_length=253, pattern=HOST_PATTERN)
    auth_variable: EnvironmentVariable | None = None
    auth_header: HeaderName = catalog.BEARER_HEADER
    auth_prefix: HeaderPrefix = catalog.BEARER_PREFIX
    value: SecretValue | None = None
    issuer: SecretIssuer | None = None

    @field_validator("host")
    @classmethod
    def lower_case(cls, host: str | None) -> str | None:
        # The proxy and the built-in hosts match a host exactly.
        if host:
            return host.lower()
        return host

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if bool(self.value) == bool(self.issuer):
            raise ValueError("provide exactly one of value or issuer")

        custom = (
            catalog.SERVICE_FIELDS & self.model_fields_set
            and self.host not in catalog.BUILT_IN_HOSTS
        )
        if custom and not (self.host and self.auth_variable):
            raise ValueError("a custom service needs host and auth_variable")
        return self

    def to_storage(self) -> dict[str, Any]:
        # A built-in host carries the whole service, so the entry keeps only the host.
        entry: dict[str, Any] = {}
        if self.host in catalog.BUILT_IN_HOSTS:
            entry = {"host": self.host}
        elif self.host:
            entry = self.model_dump(include=set(catalog.SERVICE_FIELDS))
        if self.value:
            entry["value"] = self.value.get_secret_value()
        elif self.issuer:
            entry["issuer"] = self.issuer.to_storage()
        return entry


def reject_unknown_secret_services(secrets: dict[str, SecretEntry]) -> dict[str, SecretEntry]:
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
