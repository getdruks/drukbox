from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.database import async_session_factory
from hosts.models import Host
from hosts.service import utc_now
from providers import registry as registry_module
from providers.base import VMCreateResult, VMProvider
from providers.capabilities import Egress
from providers.exe.settings import ExeSettings


class StubVMProvider(VMProvider):
    """A provider on the registry with no backend. Records its deletions."""

    name = "stub"
    diagnose_hint = "check_stub"
    supports_instance_type = True
    supports_disk_gb = True

    def __init__(self) -> None:
        self.deleted: list[str] = []

    @classmethod
    def from_settings(cls) -> "StubVMProvider":
        return cls()

    @property
    def default_image(self) -> str:
        return "stub:image"

    @property
    def bootstrap_ssh_timeout_seconds(self) -> float:
        return 0.1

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
        return VMCreateResult(name=name, ssh_port=22, ssh_username="stub")

    async def delete_vm(self, name: str) -> None:
        self.deleted.append(name)

    async def diagnose(self) -> str:
        return "stub ok"

    async def aclose(self) -> None:
        return


@pytest.fixture
def stub_provider(monkeypatch: pytest.MonkeyPatch) -> StubVMProvider:
    stub = StubVMProvider()
    monkeypatch.setattr(registry_module, "_instances", dict(registry_module._instances))
    monkeypatch.setitem(registry_module._factories, "stub", lambda: stub)
    return stub


@pytest.fixture
def create_vm(monkeypatch: pytest.MonkeyPatch, stub_provider: StubVMProvider) -> AsyncMock:
    create_vm = AsyncMock(
        return_value=VMCreateResult(
            name="sb-x",
            ssh_port=22,
            ssh_username="stub",
            ssh_host="203.0.113.1",
        )
    )
    monkeypatch.setattr(stub_provider, "create_vm", create_vm)
    monkeypatch.setattr(
        "hosts.service.HostService.scan_known_hosts",
        AsyncMock(return_value=b"203.0.113.1 ssh-ed25519 AAAA\n"),
    )
    return create_vm


async def create_host_record(*, name: str, status: str, **columns: Any) -> Host:
    now = utc_now()
    host = Host(
        name=name,
        status=status,
        internal_ssh_host=f"{name}.example.ts.net",
        created_at=now,
        updated_at=now,
        **{"image": ExeSettings().default_image, **columns},  # pyright: ignore[reportCallIssue]
    )
    async with async_session_factory() as session:
        session.add(host)
        await session.commit()
        await session.refresh(host)
    return host
