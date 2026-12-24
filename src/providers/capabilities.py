import abc
import base64
import pathlib
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, TypeVar

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from core.settings import get_settings
from host_secrets.catalog import Service
from host_secrets.placeholder import Placeholder
from providers import environment
from providers.exceptions import CapabilityUnsupportedError, ProviderCommandError

if TYPE_CHECKING:
    from providers.base import VMCreateResult

CapabilityT = TypeVar("CapabilityT")
# Records the step a template build is in, such as "pushing image".
RecordStep = Callable[[str], Awaitable[None]]

# The box itself and the cloud metadata address.
NO_PROXY = "localhost,127.0.0.1,::1,169.254.169.254"
# update-ca-certificates writes the system bundle here.
SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


def resolve_capability(provider, capability: type[CapabilityT]) -> CapabilityT:
    # ast-grep-ignore: rule-3
    if not isinstance(provider, capability):
        raise CapabilityUnsupportedError(
            f"VM provider '{provider.name}' does not support {capability.__name__}",
        )
    return provider


class SecretInjectionCapability(abc.ABC):
    """How a secret reaches one provider's boxes. ``get_environment`` returns
    what a box needs before its first secret, and ``put_secret`` the environment
    the box needs for one secret. ``push_secret`` hands a provider that needs the
    value a fresh one. ``delete_secrets`` gets the box alone, so teardown never
    reads the host row."""

    # sbx keeps the value in its own store. The proxy needs only the placeholder.
    needs_value: ClassVar[bool]

    def get_environment(self) -> dict[str, str]:
        return {}

    @abc.abstractmethod
    async def put_secret(
        self,
        *,
        vm: str,
        service: Service,
        placeholder: Placeholder,
        value: str,
    ) -> dict[str, str]: ...

    @abc.abstractmethod
    async def push_secret(self, *, vm: str, name: str, value: str) -> None: ...

    @abc.abstractmethod
    async def delete_secrets(self, *, vm: str) -> None: ...


class ProxyInjection(SecretInjectionCapability):
    """The box sends its HTTPS through the proxy, which swaps the placeholder.
    It gets the proxy's CA and the trust variables."""

    needs_value = False

    async def put_secret(
        self,
        *,
        vm: str,
        service: Service,
        placeholder: Placeholder,
        value: str,
    ) -> dict[str, str]:
        return {service.auth_variable: str(placeholder), **self.get_environment()}

    def get_environment(self) -> dict[str, str]:
        settings = get_settings()
        return {
            "HTTPS_PROXY": settings.secrets_proxy_url,
            "https_proxy": settings.secrets_proxy_url,
            "NO_PROXY": NO_PROXY,
            environment.PROXY_CA: base64.b64encode(self.get_public_certificate()).decode(),
            "SSL_CERT_FILE": SYSTEM_CA_BUNDLE,
            "REQUESTS_CA_BUNDLE": SYSTEM_CA_BUNDLE,
            "CURL_CA_BUNDLE": SYSTEM_CA_BUNDLE,
            "NODE_EXTRA_CA_CERTS": environment.PROXY_CA_PATH,
        }

    async def push_secret(self, *, vm: str, name: str, value: str) -> None:
        return

    async def delete_secrets(self, *, vm: str) -> None:
        return

    def get_public_certificate(self) -> bytes:
        """mitmproxy writes the key and the certificate into one file and the
        certificate alone into another. Only the second may reach a box."""
        path = get_settings().secrets_proxy_ca_file
        try:
            pem = pathlib.Path(path).read_bytes()
            certificate = x509.load_pem_x509_certificate(pem)
        except (OSError, ValueError) as exc:
            raise ProviderCommandError(
                f"SECRETS_PROXY_CA_FILE does not name a readable certificate: {exc}"
            ) from exc
        if b"PRIVATE KEY" in pem:
            raise ProviderCommandError(
                "SECRETS_PROXY_CA_FILE holds a private key. Name the public certificate only."
            )
        return certificate.public_bytes(Encoding.PEM)


class Egress(StrEnum):
    """Where a host's own connections may go."""

    ALL = "all"
    PUBLIC = "public"


class PublicEgressCapability:
    """Runs a host with public egress: the provider writes rules in the host's own
    network that refuse every private address, and the host cannot change them."""


class ServiceCapability(abc.ABC):
    """Runs a host that is one command with one HTTP port, and no sshd."""

    @property
    @abc.abstractmethod
    def service_ready_timeout_seconds(self) -> float:
        """How long the service of a new host may take to answer its health path."""

    @abc.abstractmethod
    async def create_service(
        self,
        *,
        name: str,
        image: str,
        env: dict[str, str],
        command: list[str],
        port: int,
    ) -> "VMCreateResult":
        """Start the command, and return the address that its port is published on."""

    @abc.abstractmethod
    async def get_service_exit(self, name: str) -> str | None:
        """The exit code and the end of the log of a service that stopped, else None."""


class TemplateCapability(abc.ABC):
    """An ABC, not a Protocol, so ``resolve_capability`` can test inheritance."""

    @abc.abstractmethod
    async def refresh_base_image(self, image: str) -> str:
        """Pull the image into the provider's stores and return its immutable reference."""

    @abc.abstractmethod
    async def build_template_image(
        self,
        *,
        base_image: str,
        setup_script: str,
        label: str,
        record_step: RecordStep,
    ) -> str: ...

    @abc.abstractmethod
    async def delete_template_image(self, image: str) -> None: ...

    async def find_builders(self) -> list[str]:
        """The names of the machines that builds of this service made at the provider
        and that still exist, for ``delete_vm``. A build deletes its own, unless its
        process dies first."""
        return []
