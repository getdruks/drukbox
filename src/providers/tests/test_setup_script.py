import shlex
from unittest.mock import AsyncMock

from providers.setup_script import TAILSCALE_INSTALL, set_up_builder
from providers.tests.builder import Builder


async def test_the_setup_script_runs_from_a_file_with_no_stdin_and_the_disk_is_flushed():
    builder = Builder(["installing"])
    record_step = AsyncMock()

    await set_up_builder(
        builder,  # pyright: ignore[reportArgumentType]
        setup_script="apt-get install -y nodejs",
        record_step=record_step,
        sudo=True,
        tailnet=False,
    )

    assert builder.commands == [
        "mktemp",
        "cat > /tmp/tmp.abc",
        "sudo sh /tmp/tmp.abc < /dev/null; status=$?; rm -f /tmp/tmp.abc; exit $status",
        "sudo sync",
    ]
    assert builder.uploads == ["apt-get install -y nodejs"]
    assert [call.args[0] for call in record_step.await_args_list] == [
        "running setup script",
        "running setup script: installing",
    ]


async def test_a_tailnet_builder_gets_tailscale_without_its_state_before_the_script():
    builder = Builder([])
    record_step = AsyncMock()

    await set_up_builder(
        builder,  # pyright: ignore[reportArgumentType]
        setup_script="true",
        record_step=record_step,
        sudo=False,
        tailnet=True,
    )

    assert builder.commands[:2] == [
        f"sh -c {shlex.quote(TAILSCALE_INSTALL)}"
        " && systemctl stop tailscaled && rm -rf /var/lib/tailscale",
        "mktemp",
    ]
    assert record_step.await_args_list[0].args == ("installing Tailscale",)
