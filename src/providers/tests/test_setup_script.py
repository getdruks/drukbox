from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from providers.setup_script import run_setup_script


@pytest.mark.asyncio
async def test_run_setup_script_under_sudo_runs_the_script_and_sync_as_root():
    process = MagicMock()
    process.stdout.__aiter__.return_value = []
    process.wait = AsyncMock(return_value=SimpleNamespace(returncode=0))
    connection = MagicMock()
    connection.run = AsyncMock(return_value=SimpleNamespace(stdout="/tmp/tmp.abc\n"))
    connection.create_process = AsyncMock(return_value=process)

    await run_setup_script(connection, setup_script="true", record_step=AsyncMock(), sudo=True)

    command = connection.create_process.await_args.args[0]
    assert command.startswith("sudo sh /tmp/tmp.abc < /dev/null;")
    assert connection.run.await_args.args[0] == "sudo sync"
