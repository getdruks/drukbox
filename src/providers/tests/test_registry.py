import pytest

from core import settings as settings_module
from hosts.tests.conftest import StubVMProvider
from providers import registry as registry_module
from providers.exceptions import UnknownProviderError
from providers.registry import (
    get_provider_names,
    get_vm_provider,
    register_vm_provider,
)


@pytest.fixture(autouse=True)
def _reset_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "_factories", dict(registry_module._factories))
    monkeypatch.setattr(registry_module, "_instances", dict(registry_module._instances))


@pytest.mark.parametrize("name", ["boat", "cloudflare", "daytona", "e2b", "vercel"])
def test_provider_is_registered(name: str) -> None:
    assert name in get_provider_names()


def test_get_vm_provider_returns_registered_factory() -> None:
    register_vm_provider(StubVMProvider)
    provider = get_vm_provider("stub")
    assert type(provider) is StubVMProvider


def test_get_vm_provider_caches_instances() -> None:
    register_vm_provider(StubVMProvider)
    first = get_vm_provider("stub")
    second = get_vm_provider("stub")
    assert first is second


def test_get_vm_provider_unknown_name_raises() -> None:
    with pytest.raises(UnknownProviderError):
        get_vm_provider("does-not-exist")


def test_get_vm_provider_without_a_name_uses_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings_module.get_settings.cache_clear()
    monkeypatch.setenv("DEFAULT_HOST_PROVIDER", "stub")
    register_vm_provider(StubVMProvider)
    try:
        provider = get_vm_provider()
        assert type(provider) is StubVMProvider
    finally:
        settings_module.get_settings.cache_clear()
