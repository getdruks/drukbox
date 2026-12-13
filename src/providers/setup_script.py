import asyncio
import collections
import pathlib
import shlex
import time
from collections.abc import AsyncIterable

import asyncssh

from providers.capabilities import RecordStep
from providers.exceptions import ProviderCommandError, ProviderTransportError

# A setup script can print thousands of lines. The step shows one per interval.
SETUP_OUTPUT_INTERVAL_SECONDS = 3.0
# A failed build's error carries the script's last lines, which explain the failure.
FAILURE_OUTPUT_LINES = 20
# A box on the tailnet needs Tailscale before it can join.
TAILSCALE_INSTALL = (pathlib.Path(__file__).parent / "scripts" / "install_tailscale.sh").read_text()
CONNECT_POLL_SECONDS = 3.0


async def show_output(lines: AsyncIterable[str], record_step: RecordStep) -> list[str]:
    """Record one line of a setup script's output per interval as the build step,
    and return the last lines."""
    output: collections.deque[str] = collections.deque(maxlen=FAILURE_OUTPUT_LINES)
    shown_at = time.monotonic()
    is_last_line_hidden = False
    try:
        async for line in lines:
            output.append(line)
            is_last_line_hidden = time.monotonic() - shown_at < SETUP_OUTPUT_INTERVAL_SECONDS
            if not is_last_line_hidden:
                await record_step(f"running setup script: {line}")
                shown_at = time.monotonic()
    finally:
        # The interval can hide the last line, the one that explains a failed script.
        if is_last_line_hidden:
            await record_step(f"running setup script: {output[-1]}")
    return list(output)


async def connect_to_builder(
    host: str,
    *,
    port: int = 22,
    username: str,
    private_key: str,
    host_key: str,
    timeout: float,
) -> asyncssh.SSHClientConnection:
    """Connect to the template builder that serves ``host_key``. Its sshd comes up
    a little after the machine runs, so this tries for ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return await asyncssh.connect(
                host,
                port=port,
                username=username,
                client_keys=[asyncssh.import_private_key(private_key)],
                known_hosts=([asyncssh.import_public_key(host_key)], [], []),
                config=None,
                agent_path=None,
            )
        except (OSError, asyncssh.Error) as exc:
            if time.monotonic() >= deadline:
                raise ProviderTransportError(
                    f"could not reach template builder {host} over SSH: {exc}"
                ) from exc
            await asyncio.sleep(CONNECT_POLL_SECONDS)


async def set_up_builder(
    connection: asyncssh.SSHClientConnection,
    *,
    setup_script: str,
    record_step: RecordStep,
    sudo: bool,
    tailnet: bool,
) -> None:
    """Run ``setup_script`` on the builder behind ``connection`` and flush its disk.
    With ``tailnet``, install Tailscale first.

    The script runs from a file with no stdin, so a command in it that reads
    stdin cannot swallow the rest of the script. A failed script raises
    ``ProviderCommandError`` with its last lines.
    """
    run_as = "sudo " if sudo else ""
    if tailnet:
        await record_step("installing Tailscale")
        # A started tailscaled made a machine key, which every host from the
        # snapshot would otherwise share.
        await connection.run(
            f"{run_as}sh -c {shlex.quote(TAILSCALE_INSTALL)}"
            f" && {run_as}systemctl stop tailscaled && {run_as}rm -rf /var/lib/tailscale",
            check=True,
        )
    await record_step("running setup script")
    path = shlex.quote(str((await connection.run("mktemp", check=True)).stdout).strip())
    await connection.run(f"cat > {path}", input=setup_script, check=True)
    process = await connection.create_process(
        f"{run_as}sh {path} < /dev/null; status=$?; rm -f {path}; exit $status",
        stderr=asyncssh.STDOUT,
        errors="replace",
    )
    # asyncssh's line iterator yields one empty string at end of stream.
    output = await show_output(
        (line.rstrip("\n") async for line in process.stdout if line), record_step
    )
    result = await process.wait()
    if result.returncode != 0:
        raise ProviderCommandError(
            f"setup script exited with status {result.returncode}:\n" + "\n".join(output)
        )
    await connection.run(f"{run_as}sync", check=True)
