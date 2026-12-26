import hashlib
from datetime import datetime

import pytest
from uuid6 import uuid7

from core.database import async_session_factory
from hosts.service import utc_now
from providers import registry as registry_module
from providers.base import VMCreateResult, VMProvider
from providers.capabilities import Egress, RecordStep, TemplateCapability
from providers.docker.images import derive_image_name
from providers.docker.tests.conftest import registry_access  # noqa: F401
from providers.exceptions import ProviderError
from templates.models import Template, TemplateStatus

SETUP_SCRIPT = "apt-get update && apt-get install -y nodejs"


class StubTemplateProvider(TemplateCapability, VMProvider):
    name = "template-stub"
    diagnose_hint = "check_template_stub"

    def __init__(self) -> None:
        self.built: list[tuple[str, str, str]] = []
        self.refreshed: list[str] = []
        self.base_image_ref = "stub@sha256:" + "a" * 64
        self.refresh_error: ProviderError | None = None
        self.deleted: list[str] = []
        self.build_error: Exception | None = None
        self.delete_error: ProviderError | None = None

    @classmethod
    def from_settings(cls) -> "StubTemplateProvider":
        return cls()

    @property
    def default_image(self) -> str:
        return "stub:base"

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
        return

    async def diagnose(self) -> str:
        return "stub ok"

    async def aclose(self) -> None:
        return

    async def refresh_base_image(self, image: str) -> str:
        self.refreshed.append(image)
        if self.refresh_error:
            raise self.refresh_error
        return self.base_image_ref

    async def build_template_image(
        self,
        *,
        base_image: str,
        setup_script: str,
        label: str,
        record_step: RecordStep,
    ) -> str:
        self.built.append((base_image, setup_script, label))
        await record_step("running setup script")
        if self.build_error:
            raise self.build_error
        return derive_image_name(base_image=base_image, setup_script=setup_script, label=label)

    async def delete_template_image(self, image: str) -> None:
        self.deleted.append(image)
        if self.delete_error:
            raise self.delete_error


@pytest.fixture
def template_provider(monkeypatch: pytest.MonkeyPatch) -> StubTemplateProvider:
    provider = StubTemplateProvider()
    monkeypatch.setattr(registry_module, "_instances", dict(registry_module._instances))
    monkeypatch.setitem(registry_module._factories, provider.name, lambda: provider)
    return provider


async def create_template_record(
    *,
    provider: str = "exe",
    status: str = TemplateStatus.AVAILABLE.value,
    base_image: str = "stub:base",
    setup_script: str = SETUP_SCRIPT,
    label: str = "",
    image: str = "",
    last_error: str = "",
    created_at: datetime | None = None,
    last_used_at: datetime | None = None,
) -> Template:
    now = created_at or utc_now()
    template = Template(
        id=uuid7(),
        provider=provider,
        base_image=base_image,
        base_image_ref="stub@sha256:" + "a" * 64,
        setup_script_hash=hashlib.sha256(setup_script.encode()).hexdigest(),
        setup_script=setup_script,
        label=label,
        image=image,
        status=status,
        last_error=last_error,
        created_at=now,
        updated_at=now,
        last_used_at=last_used_at,
    )
    async with async_session_factory() as session:
        session.add(template)
        await session.commit()
        await session.refresh(template)
    return template
