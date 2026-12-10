from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr, ValidationError

from core.settings import get_settings
from providers import exceptions as provider_exceptions
from providers.capabilities import Egress
from providers.docker import exceptions as docker_exceptions
from providers.docker.provider import DockerProvider
from providers.docker.settings import DockerSettings


def _settings(**overrides: Any) -> DockerSettings:
    return DockerSettings(**overrides)


def _api_mock() -> MagicMock:
    api = MagicMock()
    api.run_container = AsyncMock(return_value="container-id")
    api.published_ssh_port = AsyncMock(return_value=49160)
    api.remove_container = AsyncMock()
    api.build_image = MagicMock()
    api.remove_image = AsyncMock()
    api.server_version = AsyncMock(return_value="27.0.3")
    api.ensure_network = AsyncMock()
    return api


@pytest.mark.parametrize("ssh_host", ["127.0.0.1", "100.64.0.10"])
@pytest.mark.asyncio
async def test_create_vm_publishes_and_advertises_the_ssh_host(ssh_host: str):
    api = _api_mock()
    provider = DockerProvider(api, _settings(ssh_host=ssh_host))

    result = await provider.create_vm(name="sb-test", image="drukbox/sandbox:latest", env={})

    run_kwargs = api.run_container.await_args.kwargs
    assert run_kwargs["name"] == "sb-test"
    assert run_kwargs["image"] == "drukbox/sandbox:latest"
    assert run_kwargs["labels"] == {"managed-by": "drukbox", "drukbox-host-name": "sb-test"}
    # The public key is injected so the container's entrypoint can seed authorized_keys.
    assert run_kwargs["env"]["DRUKBOX_AUTHORIZED_KEY"].startswith("ssh-ed25519 ")
    assert run_kwargs["ssh_host"] == ssh_host

    assert result.ssh_host == ssh_host
    assert result.ssh_port == 49160
    assert result.ssh_username == "root"
    assert result.private_key
    assert "-----BEGIN OPENSSH PRIVATE KEY-----" in result.private_key


@pytest.mark.parametrize(
    ("image", "registry_auth"),
    [
        ("ghcr.io/acme/private-base:latest", {"username": "bot", "password": "secret"}),
        ("docker.io/library/ubuntu:24.04", None),
    ],
)
@pytest.mark.asyncio
async def test_create_vm_sends_registry_auth_only_to_the_registry_host(
    monkeypatch: pytest.MonkeyPatch, image: str, registry_auth: dict[str, str] | None
):
    monkeypatch.setattr(get_settings(), "registry_host", "ghcr.io")
    monkeypatch.setattr(get_settings(), "registry_username", "bot")
    monkeypatch.setattr(get_settings(), "registry_password", SecretStr("secret"))
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    await provider.create_vm(name="sb-test", image=image, env={})

    assert api.run_container.await_args.kwargs["registry_auth"] == registry_auth


@pytest.mark.parametrize("ssh_host", ["0.0.0.0", "::", "", "sandbox.example"])
def test_settings_reject_an_ssh_host_callers_cannot_dial(ssh_host: str):
    with pytest.raises(ValidationError):
        _settings(ssh_host=ssh_host)


@pytest.mark.asyncio
async def test_create_vm_passes_caller_env_and_names_it_for_the_entrypoint():
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    await provider.create_vm(name="sb-test", image="img", env={"FOO": "bar"})

    container_env = api.run_container.await_args.kwargs["env"]
    assert container_env["FOO"] == "bar"
    assert container_env["DRUKBOX_ENV_KEYS"] == "FOO"


@pytest.mark.asyncio
async def test_create_vm_names_the_ssh_user_for_the_entrypoint():
    api = _api_mock()
    provider = DockerProvider(api, _settings(ssh_username="druks"))

    result = await provider.create_vm(name="sb-test", image="img", env={})

    assert api.run_container.await_args.kwargs["env"]["DRUKBOX_SSH_USER"] == "druks"
    assert result.ssh_username == "druks"


@pytest.mark.parametrize("key", ["DRUKBOX_AUTHORIZED_KEY", "DRUKBOX_SSH_USER", "DRUKBOX_ENV_KEYS"])
@pytest.mark.asyncio
async def test_create_vm_rejects_caller_env_that_collides_with_reserved_keys(key: str):
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderCommandError, match="reserved"):
        await provider.create_vm(name="sb-test", image="img", env={key: "attacker"})
    api.run_container.assert_not_called()


@pytest.mark.asyncio
async def test_create_vm_removes_container_when_port_lookup_fails():
    api = _api_mock()
    api.published_ssh_port.side_effect = docker_exceptions.DockerTransportError("no port")
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderTransportError):
        await provider.create_vm(name="sb-test", image="img", env={})
    api.remove_container.assert_awaited_once_with("sb-test")


@pytest.mark.asyncio
async def test_create_vm_port_lookup_error_survives_failed_cleanup():
    # If removing the half-started container also fails, the caller must still
    # see the original provider_exceptions.ProviderTransportError, not the Docker-specific cleanup
    # exception leaking past the adapter boundary.
    api = _api_mock()
    api.published_ssh_port.side_effect = docker_exceptions.DockerTransportError("no port")
    api.remove_container.side_effect = docker_exceptions.DockerTransportError("cleanup failed")
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderTransportError, match="no port"):
        await provider.create_vm(name="sb-test", image="img", env={})
    api.remove_container.assert_awaited_once_with("sb-test")


@pytest.mark.asyncio
async def test_delete_vm_removes_container():
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    await provider.delete_vm("sb-test")

    api.remove_container.assert_awaited_once_with("sb-test")


@pytest.mark.asyncio
async def test_delete_vm_raises_not_found_when_container_missing():
    api = _api_mock()
    api.remove_container.side_effect = docker_exceptions.DockerVMNotFoundError(
        "No such container: sb-test"
    )
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderNotFoundError):
        await provider.delete_vm("sb-test")


@pytest.mark.asyncio
async def test_build_template_image_builds_and_returns_the_derived_tag():
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    image = await provider.build_template_image(
        base_image="sandbox:base",
        setup_script="apt-get update",
        label="Node tools",
        record_step=AsyncMock(),
    )

    assert image.startswith("drukbox-template:node-tools-")
    assert api.build_image.call_args.args[0] == image


@pytest.mark.asyncio
async def test_build_template_image_translates_build_failure():
    api = _api_mock()
    api.build_image.side_effect = docker_exceptions.DockerTransportError("build log tail")
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderTransportError, match="build log tail"):
        await provider.build_template_image(
            base_image="sandbox:base",
            setup_script="apt-get update",
            label="Node tools",
            record_step=AsyncMock(),
        )


@pytest.mark.asyncio
async def test_delete_template_image_removes_the_local_image():
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    await provider.delete_template_image("drukbox-template:123456789abc")

    api.remove_image.assert_awaited_once_with("drukbox-template:123456789abc")


@pytest.mark.asyncio
async def test_delete_template_image_translates_a_missing_image():
    api = _api_mock()
    api.remove_image.side_effect = docker_exceptions.DockerImageNotFoundError("No such image")
    provider = DockerProvider(api, _settings())

    with pytest.raises(provider_exceptions.ProviderNotFoundError, match="was not found"):
        await provider.delete_template_image("drukbox-template:missing")


@pytest.mark.asyncio
async def test_diagnose_returns_server_version():
    api = _api_mock()
    provider = DockerProvider(api, _settings())

    assert await provider.diagnose() == "docker server 27.0.3"


def test_default_image_reads_from_settings():
    provider = DockerProvider(_api_mock(), _settings(default_image="my/sandbox:v2"))
    assert provider.default_image == "my/sandbox:v2"


@pytest.mark.asyncio
async def test_create_vm_keeps_a_host_on_the_default_network():
    api = _api_mock()
    provider = DockerProvider(api, _settings(public_egress_network="sandbox-public"))

    await provider.create_vm(name="sb-test", image="drukbox/sandbox:latest", env={})

    assert api.run_container.await_args.kwargs["network"] == "default"
    api.ensure_network.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_vm_makes_sure_of_the_public_network_before_it_runs_the_host():
    api = _api_mock()
    provider = DockerProvider(api, _settings(public_egress_network="sandbox-public"))

    await provider.create_vm(
        name="sb-test", image="drukbox/sandbox:latest", env={}, egress=Egress.PUBLIC
    )

    api.ensure_network.assert_awaited_once_with("sandbox-public")
    assert api.run_container.await_args.kwargs["network"] == "sandbox-public"


@pytest.mark.asyncio
async def test_create_vm_refuses_public_egress_without_a_public_network():
    api = _api_mock()
    provider = DockerProvider(api, _settings(public_egress_network=None))

    with pytest.raises(
        provider_exceptions.CapabilityUnsupportedError, match="DOCKER_PUBLIC_EGRESS_NETWORK"
    ):
        await provider.create_vm(
            name="sb-test", image="drukbox/sandbox:latest", env={}, egress=Egress.PUBLIC
        )

    api.run_container.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_vm_fails_public_egress_when_the_network_cannot_be_made():
    api = _api_mock()
    api.ensure_network.side_effect = docker_exceptions.DockerTransportError("daemon down")
    provider = DockerProvider(api, _settings(public_egress_network="sandbox-public"))

    with pytest.raises(provider_exceptions.ProviderTransportError, match="daemon down"):
        await provider.create_vm(
            name="sb-test", image="drukbox/sandbox:latest", env={}, egress=Egress.PUBLIC
        )

    api.run_container.assert_not_awaited()


def test_settings_reject_a_public_network_too_long_to_name_a_bridge():
    with pytest.raises(ValidationError):
        _settings(public_egress_network="sandbox-public-x")


@pytest.mark.asyncio
async def test_create_vm_makes_the_network_again_when_a_prune_removed_it():
    api = _api_mock()
    api.run_container.side_effect = [
        docker_exceptions.DockerNetworkNotFoundError("network not found"),
        "cid",
    ]
    provider = DockerProvider(api, _settings(public_egress_network="sandbox-public"))

    await provider.create_vm(
        name="sb-test", image="drukbox/sandbox:latest", env={}, egress=Egress.PUBLIC
    )

    assert api.ensure_network.await_count == 2
    assert api.run_container.await_count == 2


def test_check_public_egress_refuses_without_a_public_network():
    provider = DockerProvider(_api_mock(), _settings(public_egress_network=None))

    with pytest.raises(
        provider_exceptions.CapabilityUnsupportedError, match="DOCKER_PUBLIC_EGRESS_NETWORK"
    ):
        provider.check_public_egress()
