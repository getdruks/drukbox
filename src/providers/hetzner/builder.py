import asyncio
import shlex
import time

import asyncssh

from providers.capabilities import RecordStep
from providers.exceptions import ProviderTransportError
from providers.setup_script import TAILSCALE_INSTALL, run_setup_script

CONNECT_POLL_SECONDS = 3.0


async def set_up_builder(
    *,
    host: str,
    private_key: str,
    host_key: str,
    setup_script: str,
    record_step: RecordStep,
    connect_timeout_seconds: float,
    tailnet: bool,
) -> None:
    """Run ``setup_script`` as root on a template builder that serves the
    ``host_key`` public key, after Tailscale for a ``tailnet`` template, and
    leave its disk ready for a snapshot."""
    deadline = time.monotonic() + connect_timeout_seconds
    # sshd and the key cloud-init installs come up a little after the server runs.
    while True:
        try:
            # Hetzner's system images have no user but root.
            connection = await asyncssh.connect(
                host,
                username="root",
                client_keys=[asyncssh.import_private_key(private_key)],
                known_hosts=([asyncssh.import_public_key(host_key)], [], []),
                config=None,
                agent_path=None,
            )
            break
        except (OSError, asyncssh.Error) as exc:
            if time.monotonic() >= deadline:
                raise ProviderTransportError(
                    f"could not reach template builder {host} over SSH: {exc}"
                ) from exc
            await asyncio.sleep(CONNECT_POLL_SECONDS)

    try:
        async with connection:
            await record_step("waiting for cloud-init")
            # cloud-init holds the apt lock while the image boots.
            await connection.run("cloud-init status --wait", check=False)
            # Every host booted from the snapshot would otherwise accept the builder's key.
            await connection.run("rm -f /root/.ssh/authorized_keys", check=True)
            if tailnet:
                await record_step("installing Tailscale")
                # A started tailscaled made a machine key, which every host from the
                # snapshot would otherwise share.
                await connection.run(
                    f"sh -c {shlex.quote(TAILSCALE_INSTALL)}"
                    " && systemctl stop tailscaled && rm -rf /var/lib/tailscale",
                    check=True,
                )
            await run_setup_script(
                connection, setup_script=setup_script, record_step=record_step, sudo=False
            )
            # Defence in depth: on a new instance cloud-init's default ssh_deletekeys
            # already replaces the builder's host keys, and this covers an image or
            # setup script that turns that off. It syncs before the hard power-off.
            await connection.run("rm -f /etc/ssh/ssh_host_* && sync", check=True)
    except (OSError, asyncssh.Error) as exc:
        raise ProviderTransportError(f"SSH to template builder {host} failed: {exc}") from exc
