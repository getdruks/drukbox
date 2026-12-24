from ipaddress import IPv4Address, IPv6Address

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DockerSettings(BaseSettings):
    """Local Docker provider configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="DOCKER_",
        extra="ignore",
    )

    default_image: str = Field(
        default="ghcr.io/getdruks/drukbox/sandbox:latest",
        description="Sandbox image with sshd; auto-pulled. Build images/local/ to customize.",
    )
    ssh_username: str = Field(
        default="root",
        description=(
            "In-container user callers SSH as. The entrypoint seeds its authorized_keys; "
            "the stock image has root only."
        ),
    )
    ssh_host: IPv4Address | IPv6Address = Field(
        default=IPv4Address("127.0.0.1"),
        description="Daemon host address where Docker publishes sshd and callers dial it.",
    )
    public_egress_allow: str = Field(
        default="",
        description=(
            "The one private address that a host with public egress may reach, as "
            "ip:port, such as 172.17.0.1:8080. Empty means none."
        ),
    )
    bootstrap_ssh_timeout_seconds: float = Field(
        default=30.0,
        description="ssh-keyscan retry budget for a freshly-started sandbox container.",
    )

    service_ready_timeout_seconds: float = Field(
        default=60.0,
        description="How long the service of a new host may take to answer its health path.",
    )

    @field_validator("ssh_host")
    @classmethod
    def reject_unspecified(cls, address: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
        if address.is_unspecified:
            raise ValueError("DOCKER_SSH_HOST must be an address callers can dial, not 0.0.0.0")
        return address

    @field_validator("public_egress_allow")
    @classmethod
    def require_an_address_and_a_port(cls, allow: str) -> str:
        if allow:
            address, _, port = allow.rpartition(":")
            # An nftables rule takes an address, so a host name is refused.
            try:
                IPv4Address(address)
            except ValueError as exc:
                raise ValueError(
                    "DOCKER_PUBLIC_EGRESS_ALLOW must be an IPv4 address and a port, "
                    "such as 172.17.0.1:8080"
                ) from exc
            if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
                raise ValueError("DOCKER_PUBLIC_EGRESS_ALLOW must end in a port from 1 to 65535")
        return allow
