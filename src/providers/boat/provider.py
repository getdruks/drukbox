import asyncio
import contextlib
import hashlib
import logging
import re
import shlex
import uuid
from typing import ClassVar, Self

import asyncssh

from core.settings import get_settings
from providers import environment
from providers.base import VMCreateResult, VMProvider
from providers.capabilities import Egress, RecordStep, TemplateCapability
from providers.exceptions import ProviderCommandError, ProviderTransportError
from providers.setup_script import TAILSCALE_INSTALL, run_setup_script
from providers.ssh_keys import generate_ed25519_keypair

from .api import COMMAND_TIMEOUT, LONGEST_COMMAND_TIMEOUT, BoatAPI
from .exceptions import BoatCommandError, BoatError, BoatNotFoundError
from .settings import BoatSettings

logger = logging.getLogger(__name__)


class BoatProvider(VMProvider, TemplateCapability):
    name: ClassVar[str] = "boat"
    diagnose_hint: ClassVar[str] = "check_boat_api_token_and_sandbox_permissions"
    supports_instance_type = True

    def __init__(self, api: BoatAPI, settings: BoatSettings, *, service_label: str) -> None:
        self.api = api
        self.settings = settings
        self.service_label = service_label
        self.tailnet = settings.tailnet

    @classmethod
    def from_settings(cls) -> Self:
        settings = BoatSettings()  # pyright: ignore[reportCallIssue]
        return cls(BoatAPI(settings), settings, service_label=get_settings().service_label)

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
        size = instance_type or self.settings.instance_type
        if size not in {"small", "default", "large"}:
            raise ProviderCommandError("Boat instance_type must be small, default, or large")
        script = environment.get_cloud_init(setup_script or "", env)
        private_key, public_key = generate_ed25519_keypair()
        resource_name = f"{self.service_label}:{name}"
        try:
            sandbox_id = await self.api.create_sandbox(
                resource_name, image=image, instance_type=size
            )
        except BoatError as exc:
            raise ProviderTransportError("Boat sandbox allocation failed") from exc
        try:
            await self.api.wait_ready(sandbox_id)
            # The script holds the environment, so it goes in on stdin: Boat keeps a
            # command's text. The tailnet bootstrap installs Tailscale on a box that lacks it.
            await self.api.run_command(
                sandbox_id,
                """sudo -n bash -e -c 'eval "$(cat)"'""",
                stdin=script,
                timeout_seconds=LONGEST_COMMAND_TIMEOUT if self.tailnet else COMMAND_TIMEOUT,
            )
            host, port, username, _ = await self.api.configure_ssh(sandbox_id, public_key)
        except (BoatError, KeyError, TypeError, ValueError) as exc:
            with contextlib.suppress(BoatError):
                await self.api.delete_sandbox(sandbox_id)
            raise ProviderCommandError(f"Boat sandbox {sandbox_id} provisioning failed") from exc
        return VMCreateResult(
            provider_id=sandbox_id,
            name=name,
            ssh_host=host,
            ssh_port=port,
            ssh_username=username,
            private_key=private_key,
        )

    async def delete_vm(self, name: str) -> None:
        sandbox_id = await self.api.find_sandbox(f"{self.service_label}:{name}")
        await self.api.delete_sandbox(sandbox_id)

    async def refresh_base_image(self, image: str) -> str:
        return image

    async def build_template_image(
        self,
        *,
        base_image: str,
        setup_script: str,
        label: str,
        record_step: RecordStep,
    ) -> str:
        identity = base_image.encode() + b"\0" + setup_script.encode()
        digest = hashlib.sha256(identity).hexdigest()[:12]
        # A saved snapshot name holds at most 63 lowercase letters, digits, and dashes.
        purpose = re.sub(r"[^a-z0-9]+", "-", f"{self.service_label}-{label}".lower())
        snapshot = f"{purpose[:50].strip('-')}-{digest}".lstrip("-")
        # Boat keeps an idempotency key for a day, so a rebuild needs a builder of its own.
        builder = f"{self.service_label}:template-builder:{uuid.uuid4().hex[:12]}"
        private_key, public_key = generate_ed25519_keypair()
        sandbox_id = ""
        timeout = get_settings().template_build_timeout
        try:
            # Bounds the builder's boot and the setup script, which can hang. The save
            # runs after it under its own deadline: Boat refuses to delete a snapshot
            # while it saves, so a cancelled save would leave it behind.
            async with asyncio.timeout(timeout):
                await record_step("creating builder sandbox")
                sandbox_id = await self.api.create_sandbox(
                    builder,
                    image=base_image,
                    instance_type=self.settings.instance_type,
                    snapshots=True,
                )
                await self.api.wait_ready(sandbox_id)
                address = await self.api.configure_ssh(sandbox_id, public_key)
                await self.set_up_builder(
                    address,
                    private_key=private_key,
                    public_key=public_key,
                    setup_script=setup_script,
                    record_step=record_step,
                )
            await record_step("saving snapshot")
            await self.api.save_snapshot(sandbox_id, snapshot)
        except TimeoutError as exc:
            raise ProviderCommandError(
                f"Boat template build exceeded the {timeout}-second build timeout"
            ) from exc
        except (BoatError, KeyError, TypeError, ValueError) as exc:
            raise ProviderCommandError(f"Boat template builder {builder} failed: {exc}") from exc
        finally:
            try:
                # A timeout during creation leaves no sandbox id, so the name finds the builder.
                await self.api.delete_sandbox(sandbox_id or await self.api.find_sandbox(builder))
            except BoatNotFoundError:
                pass
            except BoatError:
                # The snapshot or the build's own error outlives a failed cleanup.
                logger.exception("Boat template builder was not deleted: name=%s", builder)
        return snapshot

    async def find_builders(self) -> list[str]:
        label = f"{self.service_label}:"
        return [
            sandbox["name"].removeprefix(label)
            async for sandbox in self.api.list_sandboxes()
            if sandbox["name"].startswith(f"{label}template-builder:")
        ]

    async def set_up_builder(
        self,
        address: tuple[str, int, str, str],
        *,
        private_key: str,
        public_key: str,
        setup_script: str,
        record_step: RecordStep,
    ) -> None:
        """Run ``setup_script`` as root over SSH, which puts no time limit on it,
        unlike the command call that provisions a host."""
        host, port, username, host_key = address
        if not host_key:
            raise BoatCommandError("Boat returned no SSH host key to pin the builder to")
        try:
            async with asyncssh.connect(
                host,
                port=port,
                username=username,
                client_keys=[asyncssh.import_private_key(private_key)],
                known_hosts=([asyncssh.import_public_key(host_key)], [], []),
                config=None,
                agent_path=None,
            ) as connection:
                # Every host booted from the snapshot would otherwise accept the builder's key.
                key = public_key.split()[1]
                await connection.run(f"sed -i '\\|{key}|d' ~/.ssh/authorized_keys", check=True)
                if self.tailnet:
                    await record_step("installing Tailscale")
                    # A started tailscaled made a machine key, which every host from
                    # the snapshot would otherwise share.
                    await connection.run(
                        f"sudo sh -c {shlex.quote(TAILSCALE_INSTALL)}"
                        " && sudo systemctl stop tailscaled && sudo rm -rf /var/lib/tailscale",
                        check=True,
                    )
                await run_setup_script(
                    connection, setup_script=setup_script, record_step=record_step, sudo=True
                )
        except (OSError, asyncssh.Error) as exc:
            raise ProviderTransportError(f"SSH to Boat builder {host} failed: {exc}") from exc

    async def delete_template_image(self, image: str) -> None:
        await self.api.delete_snapshot(image)

    async def diagnose(self) -> str:
        return await self.api.diagnose()

    async def aclose(self) -> None:
        await self.api.aclose()
