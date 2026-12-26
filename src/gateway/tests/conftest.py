from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from core.database import async_session_factory
from gateway import server as gateway_server
from gateway.settings import GatewaySettings
from gateway.tests.localprocess import SFTP_SERVER_COMMAND, LocalProcess
from hosts.models import Host


async def insert_active_host(name: str, public_key: str, status: str = "active") -> None:
    now = datetime.now(UTC)
    async with async_session_factory() as session:
        session.add(
            Host(
                name=name,
                provider="docker-sbx",
                image="template",
                status=status,
                public_key=public_key,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()


@pytest.fixture
def gateway_settings(tmp_path):
    return GatewaySettings(
        ssh_host="127.0.0.1",
        ssh_port=0,
        bind_host="127.0.0.1",
        host_key_path=tmp_path / "gateway_host_key",
    )


@pytest.fixture
def local_provider(monkeypatch):
    LocalProcess.open_count = 0
    provider = SimpleNamespace(gateway_process_class=LocalProcess)
    monkeypatch.setattr(gateway_server, "get_vm_provider", lambda name: provider)
    return LocalProcess


@pytest.fixture(autouse=True)
def _local_sftp_server_command(monkeypatch):
    # The tests back SFTP with the host's own sftp-server, which sits at a
    # different path than the sandbox image's. Point the backend at it.
    monkeypatch.setattr("gateway.backend._SFTP_SERVER_COMMAND", SFTP_SERVER_COMMAND)


@pytest.fixture(autouse=True)
def _local_home_root(tmp_path, monkeypatch):
    # Give each test a writable per-host home root, the way the sandbox
    # uses /home.
    monkeypatch.setattr(LocalProcess, "home_root", str(tmp_path))
