import asyncio
import contextlib
import json
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import ClassVar, Self

import asyncssh

from core.settings import get_settings
from providers import environment
from providers.base import VMCreateResult, VMProvider
from providers.capabilities import Egress, RecordStep, TemplateCapability
from providers.exceptions import (
    ProviderCommandError,
    ProviderNotFoundError,
    ProviderTransportError,
)
from providers.setup_script import connect_to_builder, set_up_builder
from providers.ssh_keys import generate_ed25519_keypair

from .api import HetznerAPI
from .exceptions import HetznerNotFoundError, HetznerProviderError
from .settings import HetznerSettings


class HetznerProvider(VMProvider, TemplateCapability):
    name: ClassVar[str] = "hetzner"
    diagnose_hint: ClassVar[str] = "check_hetzner_api_token_and_location"
    # instance_type maps onto Hetzner's server type; root disk size is fixed
    # by the server type, so disk_gb stays unsupported.
    supports_instance_type = True

    def __init__(
        self,
        api: HetznerAPI,
        settings: HetznerSettings,
        *,
        service_label: str = "drukbox",
    ) -> None:
        self.api = api
        self.settings = settings
        self.tailnet = settings.tailnet
        self._service_label = service_label

    @classmethod
    def from_settings(cls) -> Self:
        core = get_settings()
        hetzner_settings = HetznerSettings()  # pyright: ignore[reportCallIssue]
        return cls(
            HetznerAPI.from_settings(hetzner_settings),
            hetzner_settings,
            service_label=core.service_label,
        )

    @property
    def default_image(self) -> str:
        return self.settings.default_image

    @property
    def bootstrap_ssh_timeout_seconds(self) -> float:
        return self.settings.bootstrap_ssh_timeout_seconds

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
    ) -> VMCreateResult:
        # Every VM gets a key of its own, on or off the tailnet. A Hetzner server has
        # a public IP and no firewall, and with no key Hetzner emails a root password.
        key_name = f"drukbox-{name}"
        private_key, public_key = generate_ed25519_keypair()
        labels = {"managed-by": self._service_label, "drukbox-host-name": name}
        try:
            await self.api.ensure_ssh_key(name=key_name, public_key=public_key, labels=labels)
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

        user_data = environment.get_cloud_init(setup_script or "", env)
        username = self.settings.ssh_username
        if username != "root":
            # cloud-config adds the user in cloud-init's network stage, ahead of
            # sshd, so the key works once ssh-keyscan answers. The script runs later.
            # "default" keeps the image's own default user.
            cloud_config = {
                "users": [
                    "default",
                    {
                        "name": username,
                        "shell": "/bin/bash",
                        "sudo": "ALL=(ALL) NOPASSWD:ALL",
                        "ssh_authorized_keys": [public_key],
                    },
                ]
            }
            message = MIMEMultipart()
            message.attach(MIMEText(f"#cloud-config\n{json.dumps(cloud_config)}\n", "cloud-config"))
            message.attach(MIMEText(user_data, "x-shellscript"))
            user_data = message.as_string()
        try:
            server_id = await self.api.create_server(
                name=name,
                image=image,
                server_type=instance_type,
                ssh_key_name=key_name,
                user_data=user_data,
                labels=labels,
            )
        except HetznerProviderError as exc:
            await self.api.delete_ssh_key(key_name)
            raise ProviderTransportError(str(exc)) from exc

        try:
            ssh_host = await self.api.wait_for_running_with_ip(server_id)
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

        return VMCreateResult(
            provider_id=server_id,
            name=name,
            ssh_port=22,
            ssh_host=ssh_host,
            ssh_username=username,
            private_key=private_key,
        )

    async def delete_vm(self, name: str) -> None:
        # The key goes first, since an earlier teardown can have deleted the server
        # and left the key. A missing server is the only not-found signal.
        try:
            await self.api.delete_ssh_key(f"drukbox-{name}")
            server_id = await self.api.find_server_id_by_name(name)
            if not server_id:
                raise ProviderNotFoundError(f"hetzner VM '{name}' was not found")
            await self.api.delete_server(server_id)
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

    async def refresh_base_image(self, image: str) -> str:
        # An id names one image already.
        if image.isdigit():
            return image
        try:
            return await self.api.find_image_id(image)
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

    async def build_template_image(
        self,
        *,
        base_image: str,
        setup_script: str,
        label: str,
        record_step: RecordStep,
    ) -> str:
        # The builder joins no tailnet and gets no env, so the snapshot holds no secret.
        name = f"template-{uuid.uuid4().hex[:12]}"
        key_name = f"drukbox-{name}"
        private_key, public_key = generate_ed25519_keypair()
        host_private_key, host_public_key = generate_ed25519_keypair()
        # cloud-init deletes the image's host keys and writes these before sshd
        # starts, so the build's first connection can pin the builder's host key.
        cloud_config = {
            "ssh_keys": {"ed25519_private": host_private_key, "ed25519_public": host_public_key}
        }
        labels = {
            "managed-by": self._service_label,
            "drukbox-host-name": name,
            "drukbox-template-builder": "true",
        }
        timeout = get_settings().template_build_timeout
        try:
            # Bounds the boot and the setup script, which can hang. The snapshot
            # actions run after it, bounded by their own deadline, so a timeout
            # never cancels a snapshot halfway and orphans it.
            async with asyncio.timeout(timeout):
                await record_step("booting builder")
                await self.api.ensure_ssh_key(name=key_name, public_key=public_key, labels=labels)
                server_id = await self.api.create_server(
                    name=name,
                    image=base_image,
                    ssh_key_name=key_name,
                    user_data=f"#cloud-config\n{json.dumps(cloud_config)}\n",
                    labels=labels,
                )
                host = await self.api.wait_for_running_with_ip(server_id)
                # Hetzner's system images have no user but root.
                async with await connect_to_builder(
                    host,
                    username="root",
                    private_key=private_key,
                    host_key=host_public_key,
                    timeout=self.settings.bootstrap_ssh_timeout_seconds,
                ) as connection:
                    await record_step("waiting for cloud-init")
                    # cloud-init holds the apt lock while the image boots.
                    await connection.run("cloud-init status --wait", check=False)
                    # Every host booted from the snapshot would otherwise accept the
                    # builder's key.
                    await connection.run("rm -f /root/.ssh/authorized_keys", check=True)
                    await set_up_builder(
                        connection,
                        setup_script=setup_script,
                        record_step=record_step,
                        sudo=False,
                        tailnet=self.tailnet,
                    )
                    # cloud-init replaces the host keys of a new instance by default. This
                    # covers an image or a script that turns that off, and syncs before
                    # the hard power-off.
                    await connection.run("rm -f /etc/ssh/ssh_host_* && sync", check=True)
            await record_step("powering off builder")
            await self.api.power_off(server_id)
            await record_step("creating snapshot")
            return await self.api.create_snapshot(
                server_id,
                description=label,
                labels={"managed-by": self._service_label},
            )
        except TimeoutError as exc:
            raise ProviderCommandError(
                f"template build exceeded the {timeout}-second build timeout"
            ) from exc
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc
        except (OSError, asyncssh.Error) as exc:
            raise ProviderTransportError(f"SSH to template builder {name} failed: {exc}") from exc
        finally:
            # The janitor deletes a builder that outlives this.
            with contextlib.suppress(ProviderNotFoundError, ProviderTransportError):
                await self.delete_vm(name)

    async def find_builders(self) -> list[str]:
        try:
            return await self.api.find_server_names(
                f"managed-by={self._service_label},drukbox-template-builder"
            )
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

    async def delete_template_image(self, image: str) -> None:
        try:
            await self.api.delete_image(image)
        except HetznerNotFoundError as exc:
            raise ProviderNotFoundError(f"hetzner snapshot '{image}' was not found") from exc
        except HetznerProviderError as exc:
            raise ProviderTransportError(str(exc)) from exc

    async def aclose(self) -> None:
        await self.api.aclose()

    async def diagnose(self) -> str:
        count = await self.api.count_servers()
        return f"location={self.settings.location} servers={count}"
