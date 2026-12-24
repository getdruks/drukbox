import abc
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, Generic, NamedTuple, Protocol, Self, TypeVar

import asyncssh

from providers.capabilities import Egress, ProxyInjection, SecretInjectionCapability
from providers.exceptions import ProviderTransportError


@dataclass(frozen=True)
class VMCreateResult:
    name: str
    # Empty for a host that runs a service: it has no sshd.
    ssh_username: str
    # Empty when the VM has no address of its own.
    ssh_host: str = ""
    ssh_port: int = 0
    private_key: str | None = None
    # The gateway authenticates callers with it.
    public_key: str | None = None
    # Where the port of a service is published. None for each other host.
    http_host: str | None = None
    http_port: int | None = None


class TerminalSize(NamedTuple):
    columns: int
    rows: int

    def __str__(self):
        return f"{self.columns}x{self.rows}"


class SandboxProcess(abc.ABC):
    """One live process in a sandbox. The receive methods return b"" at the end."""

    @classmethod
    @abc.abstractmethod
    async def open(
        cls,
        name: str,
        *,
        command: str | None,
        terminal: TerminalSize | None,
    ) -> "SandboxProcess":
        """A shell when command is None. A PTY when terminal is given."""
        ...  # pragma: no cover

    @abc.abstractmethod
    async def receive(self, max_bytes: int) -> bytes: ...  # pragma: no cover

    @abc.abstractmethod
    async def receive_stderr(self, max_bytes: int) -> bytes: ...  # pragma: no cover

    @abc.abstractmethod
    def send(self, data: bytes) -> None: ...  # pragma: no cover

    @abc.abstractmethod
    def send_eof(self) -> None: ...  # pragma: no cover

    @abc.abstractmethod
    def resize(self, size: TerminalSize) -> None: ...  # pragma: no cover

    @abc.abstractmethod
    async def wait(self) -> int: ...  # pragma: no cover

    @abc.abstractmethod
    async def aclose(self) -> None: ...  # pragma: no cover


class VMSettings(Protocol):
    default_image: str
    bootstrap_ssh_timeout_seconds: float


SettingsT = TypeVar("SettingsT", bound=VMSettings)


class VMProvider(abc.ABC, Generic[SettingsT]):
    name: ClassVar[str]
    settings: SettingsT
    secrets: SecretInjectionCapability = ProxyInjection()
    # None when the hosts have an sshd of their own and no gateway.
    gateway_process_class: ClassVar[type[SandboxProcess] | None] = None
    # The remediation slug of a failed /doctor probe.
    diagnose_hint: ClassVar[str]
    diagnose_timeout_seconds: ClassVar[float] = 5.0
    # HostService rejects a sized request before any row or VM exists.
    supports_instance_type: ClassVar[bool] = False
    supports_disk_gb: ClassVar[bool] = False
    supports_cpu: ClassVar[bool] = False
    supports_memory_gb: ClassVar[bool] = False
    # Hosts join the tailnet at boot and callers reach them over it.
    tailnet: bool = False
    # Set when the provider stops every VM this long after create.
    max_lifetime: timedelta | None = None

    @classmethod
    @abc.abstractmethod
    def from_settings(cls) -> Self: ...

    @property
    def default_image(self) -> str:
        return self.settings.default_image

    @property
    def bootstrap_ssh_timeout_seconds(self) -> float:
        return self.settings.bootstrap_ssh_timeout_seconds

    @abc.abstractmethod
    async def create_vm(
        self,
        *,
        name: str,
        image: str,
        env: dict[str, str] | None = None,
        setup_script: str | None = None,
        instance_type: str | None = None,
        disk_gb: int | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        egress: Egress = Egress.ALL,
    ) -> VMCreateResult: ...

    @abc.abstractmethod
    async def delete_vm(self, name: str) -> None: ...

    def lease_end(self, created_at: datetime, expires_at: datetime | None) -> datetime | None:
        if self.max_lifetime:
            stop = created_at + self.max_lifetime
            return min(expires_at, stop) if expires_at else stop
        return expires_at

    async def get_sleeping_vms(self) -> set[str]:
        """Names of the VMs the provider stopped while idle and starts again
        on the next connection."""
        return set()

    async def open_gateway_tunnel(self, name: str) -> asyncssh.SSHClientConnection:
        """Open an SSH tunnel into a gateway host's sandbox. The gateway
        forwards TCP channels through it."""
        raise ProviderTransportError(f"{self.name} hosts have no gateway tunnel")

    @abc.abstractmethod
    async def diagnose(self) -> str:
        """One cheap read-only probe. Raise on failure: /doctor classifies the error."""
        ...

    @abc.abstractmethod
    async def aclose(self) -> None: ...
