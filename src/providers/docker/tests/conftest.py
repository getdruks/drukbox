import pytest
from pydantic import SecretStr

from core.settings import get_settings


@pytest.fixture
def registry_access(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "registry_host", "ghcr.io")
    monkeypatch.setattr(get_settings(), "registry_username", "bot")
    monkeypatch.setattr(get_settings(), "registry_password", SecretStr("secret"))
