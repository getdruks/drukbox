import contextlib
from typing import ClassVar, Self

from core.settings import get_settings
from providers import capabilities
from providers import exceptions as provider_exceptions
from providers.base import VMCreateResult, VMProvider
from providers.ssh_keys import generate_ed25519_keypair

from .api import DockerAPI
from .exceptions import DockerProviderError, DockerVMNotFoundError
from .images import build_derived_image, remove_derived_image
from .settings import DockerSettings

_AUTHORIZED_KEY_ENV = "DRUKBOX_AUTHORIZED_KEY"
_SSH_USER_ENV = "DRUKBOX_SSH_USER"
_ENV_KEYS_ENV = "DRUKBOX_ENV_KEYS"
_RESERVED_ENV_KEYS = frozenset({_AUTHORIZED_KEY_ENV, _SSH_USER_ENV, _ENV_KEYS_ENV})
# The rules of a host with public egress, in its own network. The box's services
# listen on loopback, callers reach its sshd through the published port, and a
# resolver is often on a private address. %s is the rule of the one private address
# that DOCKER_PUBLIC_EGRESS_ALLOW names. A refused connect fails at once.
_PUBLIC_EGRESS_RULESET = """\
table inet drukbox_egress {
  chain output {
    type filter hook output priority filter; policy accept;
    oif "lo" accept
    ct state established,related accept
    meta l4proto { tcp, udp } th dport 53 accept
    %s
    meta nfproto ipv6 reject with icmpx type admin-prohibited
    ip daddr {
      0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12,
      192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24,
      203.0.113.0/24, 224.0.0.0/4, 240.0.0.0/4
    } reject with icmpx type admin-prohibited
  }
}
"""


class DockerProvider(
    VMProvider,
    capabilities.TemplateCapability,
    capabilities.PublicEgressCapability,
    capabilities.ServiceCapability,
):
    # A sandbox container runs a real sshd, published on DOCKER_SSH_HOST, so
    # callers get scp, sftp, and agent forwarding natively. The SSH gateway is
    # for providers without an sshd of their own. A container that runs a
    # service has no sshd: its one port is published on the same address.
    name: ClassVar[str] = "docker"
    diagnose_hint: ClassVar[str] = "check_docker_daemon_is_running"

    def __init__(
        self,
        api: DockerAPI,
        settings: DockerSettings,
        *,
        service_label: str = "drukbox",
    ) -> None:
        self.api = api
        self.settings = settings
        self._service_label = service_label

    @classmethod
    def from_settings(cls) -> Self:
        core = get_settings()
        return cls(
            DockerAPI(),
            DockerSettings(),  # pyright: ignore[reportCallIssue]
            service_label=core.service_label,
        )

    @property
    def default_image(self) -> str:
        return self.settings.default_image

    @property
    def bootstrap_ssh_timeout_seconds(self) -> float:
        return self.settings.bootstrap_ssh_timeout_seconds

    @property
    def service_ready_timeout_seconds(self) -> float:
        return self.settings.service_ready_timeout_seconds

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
        egress: capabilities.Egress = capabilities.Egress.ALL,
    ) -> VMCreateResult:
        caller_env = env or {}
        # These names carry the per-VM public key, the SSH user, and the env-key
        # manifest the entrypoint reads; a caller-supplied value would clobber
        # the generated key (locking the caller out), seed another user, or
        # rewrite the manifest. Reject rather than let `**caller_env` silently win.
        if reserved := _RESERVED_ENV_KEYS.intersection(caller_env):
            raise provider_exceptions.ProviderCommandError(
                f"env keys reserved by the docker provider are not allowed: "
                f"{', '.join(sorted(reserved))}"
            )

        private_key, public_key = generate_ed25519_keypair()
        # The sandbox entrypoint seeds the SSH user's authorized_keys from the
        # public key and persists the named caller vars into the session env.
        container_env = {
            _AUTHORIZED_KEY_ENV: public_key,
            _SSH_USER_ENV: self.settings.ssh_username,
            _ENV_KEYS_ENV: " ".join(caller_env),
            **caller_env,
        }
        labels = {"managed-by": self._service_label, "drukbox-host-name": name}
        dropped_capabilities: tuple[str, ...] = ()
        if egress == capabilities.Egress.PUBLIC:
            # Without NET_RAW, root in the box cannot send a packet past the rules.
            dropped_capabilities = ("NET_RAW",)
        try:
            await self.api.run_container(
                name=name,
                image=image,
                env=container_env,
                labels=labels,
                ssh_host=str(self.settings.ssh_host),
                dropped_capabilities=dropped_capabilities,
                registry_auth=get_settings().get_registry_auth(image),
            )
        except DockerProviderError as exc:
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc

        try:
            if egress == capabilities.Egress.PUBLIC:
                allowed = ""
                if self.settings.public_egress_allow:
                    address, _, port = self.settings.public_egress_allow.rpartition(":")
                    allowed = f"ip daddr {address} tcp dport {port} accept"
                await self.api.load_nftables_ruleset(name, _PUBLIC_EGRESS_RULESET % allowed)
            ssh_port = await self.api.published_port(name)
        except DockerProviderError as exc:
            # Best-effort cleanup of the half-started container: a failure here
            # must not mask the original error or leak a Docker-specific
            # exception past the boundary. The janitor reaps it by name if this
            # doesn't land.
            with contextlib.suppress(DockerProviderError):
                await self.api.remove_container(name)
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc

        return VMCreateResult(
            provider_id=name,
            name=name,
            ssh_port=ssh_port,
            ssh_host=str(self.settings.ssh_host),
            ssh_username=self.settings.ssh_username,
            private_key=private_key,
        )

    async def create_service(
        self,
        *,
        name: str,
        image: str,
        env: dict[str, str],
        command: list[str],
        port: int,
    ) -> VMCreateResult:
        # The container gets the env as it is, and none of the variables of an SSH
        # box: it runs no sshd, so it has no key and no user to seed.
        try:
            await self.api.run_container(
                name=name,
                image=image,
                env=env,
                labels={"managed-by": self._service_label, "drukbox-host-name": name},
                ssh_host=str(self.settings.ssh_host),
                registry_auth=get_settings().get_registry_auth(image),
                command=command,
                port=port,
            )
        except DockerProviderError as exc:
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc
        try:
            http_port = await self.api.published_port(name, port)
        except DockerProviderError as exc:
            # The cleanup must not mask the error of the port.
            with contextlib.suppress(DockerProviderError):
                await self.api.remove_container(name)
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc
        return VMCreateResult(
            provider_id=name,
            name=name,
            ssh_username="",
            http_host=str(self.settings.ssh_host),
            http_port=http_port,
        )

    async def get_service_exit(self, name: str) -> str | None:
        try:
            return await self.api.get_exit(name)
        except DockerProviderError as exc:
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc

    async def delete_vm(self, name: str) -> None:
        try:
            await self.api.remove_container(name)
        except DockerVMNotFoundError as exc:
            raise provider_exceptions.ProviderNotFoundError(
                f"docker container '{name}' was not found"
            ) from exc
        except DockerProviderError as exc:
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc

    async def refresh_base_image(self, image: str) -> str:
        try:
            return await self.api.pull_image(
                image, registry_auth=get_settings().get_registry_auth(image)
            )
        except DockerProviderError as exc:
            raise provider_exceptions.ProviderTransportError(str(exc)) from exc

    async def build_template_image(
        self,
        *,
        base_image: str,
        setup_script: str,
        label: str,
        record_step: capabilities.RecordStep,
    ) -> str:
        return await build_derived_image(
            self.api,
            base_image=base_image,
            setup_script=setup_script,
            label=label,
            record_step=record_step,
        )

    async def delete_template_image(self, image: str) -> None:
        await remove_derived_image(self.api, image)

    async def diagnose(self) -> str:
        return f"docker server {await self.api.server_version()}"

    async def aclose(self) -> None:
        await self.api.aclose()
