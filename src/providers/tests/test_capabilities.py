import base64
import uuid
from pathlib import Path

import pytest

from core.settings import get_settings
from host_secrets.catalog import CATALOG
from host_secrets.placeholder import Placeholder
from hosts.tests.conftest import StubVMProvider
from providers import capabilities
from providers.aws.provider import AWSProvider
from providers.base import VMProvider
from providers.docker.provider import DockerProvider
from providers.environment import get_persist
from providers.exceptions import CapabilityUnsupportedError, ProviderCommandError
from providers.exe.provider import ExeProvider
from providers.exoscale.provider import ExoscaleProvider
from providers.hetzner.provider import HetznerProvider
from templates.tests.conftest import StubTemplateProvider

TEST_CERTIFICATE = Path(__file__).parents[3] / "env" / "test-proxy-ca.pem"


def test_resolve_capability_returns_implementing_provider() -> None:
    provider = StubTemplateProvider()
    assert capabilities.resolve_capability(provider, capabilities.TemplateCapability) is provider


def test_resolve_capability_refuses_provider_without_capability() -> None:
    with pytest.raises(CapabilityUnsupportedError, match="'stub' does not support"):
        capabilities.resolve_capability(StubVMProvider(), capabilities.TemplateCapability)


async def test_the_proxy_injection_hands_the_box_its_placeholder_the_proxy_and_the_ca(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    certificate = tmp_path / "ca.pem"
    certificate.write_bytes(TEST_CERTIFICATE.read_bytes())
    monkeypatch.setattr(get_settings(), "secrets_proxy_url", "http://proxy.test:8880")
    monkeypatch.setattr(get_settings(), "secrets_proxy_ca_file", str(certificate))
    placeholder = Placeholder.mint(uuid.uuid4(), "anthropic")
    injection = capabilities.ProxyInjection()

    environment = await injection.put_secret(
        vm="sb-one", service=CATALOG["anthropic"], placeholder=placeholder, value=""
    )

    assert injection.get_environment() == {
        name: value for name, value in environment.items() if name != "ANTHROPIC_AUTH_TOKEN"
    }
    assert environment == {
        "ANTHROPIC_AUTH_TOKEN": str(placeholder),
        "HTTPS_PROXY": "http://proxy.test:8880",
        "https_proxy": "http://proxy.test:8880",
        "NO_PROXY": "localhost,127.0.0.1,::1,169.254.169.254",
        "SECRETS_PROXY_CA": base64.b64encode(certificate.read_bytes()).decode(),
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
        "CURL_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
        "NODE_EXTRA_CA_CERTS": "/usr/local/share/ca-certificates/drukbox.crt",
    }
    # Every value must survive pam_env, the base64 certificate included.
    get_persist(environment)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "does not name a readable certificate"),
        (b"not a certificate", "does not name a readable certificate"),
        (
            b"-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n",
            "does not name a readable certificate",
        ),
        (
            b"-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n"
            + TEST_CERTIFICATE.read_bytes(),
            "holds a private key",
        ),
    ],
)
async def test_the_proxy_injection_hands_out_a_public_certificate_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes, reason: str
) -> None:
    path = tmp_path / "ca.pem"
    path.write_bytes(content)
    monkeypatch.setattr(get_settings(), "secrets_proxy_ca_file", str(path))

    with pytest.raises(ProviderCommandError, match=reason):
        await capabilities.ProxyInjection().put_secret(
            vm="sb-one",
            service=CATALOG["anthropic"],
            placeholder=Placeholder.mint(uuid.uuid4(), "anthropic"),
            value="",
        )


@pytest.mark.parametrize(
    "provider",
    [DockerProvider, ExeProvider, AWSProvider, HetznerProvider, ExoscaleProvider],
)
def test_every_provider_but_docker_sbx_injects_through_the_proxy(
    provider: type[VMProvider],
) -> None:
    assert type(provider.secrets) is capabilities.ProxyInjection
