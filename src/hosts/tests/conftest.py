from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from providers import registry as registry_module
from providers.base import VMCreateResult, VMProvider
from providers.capabilities import Egress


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
        return VMCreateResult(provider_id=name, name=name, ssh_port=22, ssh_username="stub")

    async def delete_vm(self, name: str) -> None:
        self.deleted.append(name)

    async def diagnose(self) -> str:
        return "stub ok"

    async def aclose(self) -> None:
        return


@pytest.fixture
def stub_provider() -> Iterator[StubVMProvider]:
    factories = dict(registry_module._factories)
    instances = dict(registry_module._instances)
    stub = StubVMProvider()
    registry_module._factories["stub"] = lambda: stub
    try:
        yield stub
    finally:
        registry_module._factories.clear()
        registry_module._factories.update(factories)
        registry_module._instances.clear()
        registry_module._instances.update(instances)


@pytest.fixture
def create_vm(monkeypatch: pytest.MonkeyPatch, stub_provider: StubVMProvider) -> AsyncMock:
    create_vm = AsyncMock(
        return_value=VMCreateResult(
            provider_id="sb-x",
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
