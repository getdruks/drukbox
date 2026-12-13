import asyncio
import email
import email.policy
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.settings import get_settings
from providers import environment
from providers.exceptions import (
    ProviderCommandError,
    ProviderNotFoundError,
    ProviderTransportError,
)
from providers.hetzner.exceptions import HetznerNotFoundError, HetznerTransportError
from providers.hetzner.provider import HetznerProvider
from providers.hetzner.settings import HetznerSettings
from providers.tests.builder import Builder


def _settings(**overrides: Any) -> HetznerSettings:
    base: dict[str, Any] = {
        "api_token": "hetzner-token",
        "location": "nbg1",
        "server_type": "cx23",
    }
    base.update(overrides)
    return HetznerSettings(**base)


def _api_mock() -> MagicMock:
    api = MagicMock()
    api.ensure_ssh_key = AsyncMock()
    api.delete_ssh_key = AsyncMock()
    api.create_server = AsyncMock(return_value="12345")
    api.wait_for_running_with_ip = AsyncMock(return_value="203.0.113.7")
    api.find_server_id_by_name = AsyncMock(return_value=None)
    api.delete_server = AsyncMock()
    api.find_image_id = AsyncMock()
    api.power_off = AsyncMock()
    api.create_snapshot = AsyncMock()
    api.delete_image = AsyncMock()
    return api


async def test_create_vm_mints_key_and_returns_public_ip_and_private_key():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    result = await provider.create_vm(
        name="sb-test", image="ubuntu-24.04", env={"FOO": "bar"}, setup_script="echo hi"
    )

    api.ensure_ssh_key.assert_awaited_once()
    key_kwargs = api.ensure_ssh_key.await_args.kwargs
    assert key_kwargs["name"] == "drukbox-sb-test"
    assert key_kwargs["labels"] == {"managed-by": "drukbox", "drukbox-host-name": "sb-test"}

    server_kwargs = api.create_server.await_args.kwargs
    assert server_kwargs["name"] == "sb-test"
    assert server_kwargs["image"] == "ubuntu-24.04"
    assert server_kwargs["ssh_key_name"] == "drukbox-sb-test"
    # The bootstrap script gets the caller env prepended as shell exports.
    assert "export FOO=bar" in server_kwargs["user_data"]

    assert result.ssh_host == "203.0.113.7"
    assert result.ssh_port == 22
    assert result.ssh_username == "root"
    assert result.private_key
    assert "-----BEGIN OPENSSH PRIVATE KEY-----" in result.private_key


async def test_create_vm_passes_instance_type_as_server_type():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    await provider.create_vm(
        name="sb-test",
        image="ubuntu-24.04",
        env={},
        setup_script="echo hi",
        instance_type="cx33",
    )

    assert api.create_server.await_args.kwargs["server_type"] == "cx33"


async def test_create_vm_deletes_key_when_create_server_fails():
    api = _api_mock()
    api.create_server.side_effect = HetznerTransportError("boom")
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderTransportError):
        await provider.create_vm(
            name="sb-test", image="ubuntu-24.04", env={}, setup_script="echo hi"
        )
    api.delete_ssh_key.assert_awaited_once_with("drukbox-sb-test")


async def test_create_vm_adds_a_non_root_user_with_the_key_and_sudo():
    api = _api_mock()
    provider = HetznerProvider(api, _settings(ssh_username="druks"))

    result = await provider.create_vm(
        name="sb-test", image="ubuntu-24.04", env={"FOO": "bar"}, setup_script="echo hi"
    )

    assert result.ssh_username == "druks"
    user_data = email.message_from_string(
        api.create_server.await_args.kwargs["user_data"], policy=email.policy.default
    )
    cloud_config, script = user_data.iter_parts()
    assert cloud_config.get_content_type() == "text/cloud-config"
    header, _, body = cloud_config.get_content().partition("\n")
    assert header == "#cloud-config"
    assert json.loads(body)["users"] == [
        "default",
        {
            "name": "druks",
            "shell": "/bin/bash",
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "ssh_authorized_keys": [api.ensure_ssh_key.await_args.kwargs["public_key"]],
        },
    ]
    assert script.get_content_type() == "text/x-shellscript"
    assert script.get_content() == environment.get_cloud_init("echo hi", {"FOO": "bar"})


async def test_create_vm_as_root_sends_the_script_alone():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    await provider.create_vm(name="sb-test", image="ubuntu-24.04", env={}, setup_script="echo hi")

    assert api.create_server.await_args.kwargs["user_data"] == "#!/bin/sh\necho hi"


async def test_delete_vm_deletes_server_and_key():
    api = _api_mock()
    api.find_server_id_by_name.return_value = "12345"
    provider = HetznerProvider(api, _settings())

    await provider.delete_vm("sb-test")

    api.delete_server.assert_awaited_once_with("12345")
    api.delete_ssh_key.assert_awaited_once_with("drukbox-sb-test")


async def test_delete_vm_raises_not_found_when_server_missing():
    api = _api_mock()
    api.find_server_id_by_name.return_value = None
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderNotFoundError):
        await provider.delete_vm("sb-missing")
    api.delete_server.assert_not_called()


async def test_delete_vm_deletes_key_even_when_server_already_gone():
    # A prior teardown may have deleted the server but failed on the key; the
    # key must still be reclaimed, not stranded behind the not-found short-circuit.
    api = _api_mock()
    api.find_server_id_by_name.return_value = None
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderNotFoundError):
        await provider.delete_vm("sb-test")
    api.delete_ssh_key.assert_awaited_once_with("drukbox-sb-test")
    api.delete_server.assert_not_called()


def test_default_image_reads_from_settings():
    provider = HetznerProvider(_api_mock(), _settings(default_image="debian-12"))
    assert provider.default_image == "debian-12"


@pytest.fixture
def builder(monkeypatch) -> Builder:
    builder = Builder(["installing"])
    monkeypatch.setattr("providers.setup_script.asyncssh.connect", builder.connect)
    return builder


def _builder_api_mock():
    api = _api_mock()
    api.wait_for_running_with_ip.return_value = "203.0.113.10"
    api.find_server_id_by_name.return_value = "12345"
    api.create_snapshot.return_value = "777"
    return api


async def _build(provider: HetznerProvider, setup_script: str, steps: list[str]):
    async def record_step(step: str) -> None:
        steps.append(step)

    return await provider.build_template_image(
        base_image="161547269",
        setup_script=setup_script,
        label="python tools",
        record_step=record_step,
    )


async def test_build_template_image_runs_the_script_and_snapshots_the_builder(builder):
    api = _builder_api_mock()
    steps: list[str] = []

    image = await _build(HetznerProvider(api, _settings()), "apt-get install -y python3", steps)

    assert image == "777"
    assert builder.commands[:2] == ["cloud-init status --wait", "rm -f /root/.ssh/authorized_keys"]
    assert builder.commands[-2:] == ["sync", "rm -f /etc/ssh/ssh_host_* && sync"]
    assert builder.uploads == ["apt-get install -y python3"]
    server_kwargs = api.create_server.await_args.kwargs
    assert server_kwargs["image"] == "161547269"
    assert server_kwargs["labels"]["drukbox-template-builder"] == "true"
    host_key = json.loads(server_kwargs["user_data"].removeprefix("#cloud-config\n"))["ssh_keys"]
    assert host_key["ed25519_private"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    connection = builder.connections[0]
    assert connection["host"] == "203.0.113.10"
    pinned = connection["known_hosts"][0][0].export_public_key().decode()
    assert pinned.split()[:2] == host_key["ed25519_public"].split()[:2]
    builder_name = server_kwargs["name"]
    assert server_kwargs["ssh_key_name"] == f"drukbox-{builder_name}"
    timeout = get_settings().template_build_timeout
    api.power_off.assert_awaited_once_with("12345", timeout=timeout)
    api.create_snapshot.assert_awaited_once_with(
        "12345", description="python tools", labels={"managed-by": "drukbox"}, timeout=timeout
    )
    api.delete_ssh_key.assert_awaited_once_with(f"drukbox-{builder_name}")
    api.delete_server.assert_awaited_once_with("12345")
    assert steps == [
        "booting builder",
        "waiting for cloud-init",
        "running setup script",
        "running setup script: installing",
        "powering off builder",
        "creating snapshot",
    ]


async def test_a_tailnet_template_installs_tailscale_before_the_script(builder):
    provider = HetznerProvider(_builder_api_mock(), _settings(tailnet=True))
    steps: list[str] = []

    await _build(provider, "true", steps)

    assert "installing Tailscale" in steps


async def test_build_template_image_fails_with_the_script_output_and_deletes_the_builder(
    builder,
):
    builder.lines = ["fetching", "E: no such package"]
    builder.returncode = 3
    api = _builder_api_mock()
    steps: list[str] = []

    with pytest.raises(ProviderCommandError, match="status 3") as raised:
        await _build(HetznerProvider(api, _settings()), "exit 3", steps)

    assert "fetching\nE: no such package" in str(raised.value)
    assert steps[-1] == "running setup script: E: no such package"
    api.power_off.assert_not_awaited()
    api.create_snapshot.assert_not_awaited()
    builder_name = api.create_server.await_args.kwargs["name"]
    api.delete_ssh_key.assert_awaited_once_with(f"drukbox-{builder_name}")
    api.delete_server.assert_awaited_once_with("12345")


async def test_a_failed_builder_delete_keeps_the_snapshot(builder):
    api = _builder_api_mock()
    api.delete_server.side_effect = HetznerTransportError("locked")

    assert await _build(HetznerProvider(api, _settings()), "true", []) == "777"


async def test_build_template_image_deletes_the_key_when_the_builder_never_boots():
    api = _builder_api_mock()
    api.create_server.side_effect = HetznerTransportError("no capacity")
    api.find_server_id_by_name.return_value = None

    with pytest.raises(ProviderTransportError, match="no capacity"):
        await _build(HetznerProvider(api, _settings()), "true", [])

    api.delete_ssh_key.assert_awaited_once()
    api.delete_server.assert_not_awaited()


async def test_build_template_image_fails_when_ssh_never_answers(monkeypatch):
    monkeypatch.setattr(
        "providers.setup_script.asyncssh.connect",
        MagicMock(side_effect=OSError("connection refused")),
    )
    api = _builder_api_mock()
    provider = HetznerProvider(api, _settings(bootstrap_ssh_timeout_seconds=0))

    with pytest.raises(ProviderTransportError, match="could not reach template builder"):
        await _build(provider, "true", [])

    api.delete_server.assert_awaited_once_with("12345")


async def test_build_template_image_deletes_the_builder_after_the_build_timeout(monkeypatch):
    monkeypatch.setattr(get_settings(), "template_build_timeout", 0)
    api = _builder_api_mock()

    async def never_running(server_id: str) -> str:
        await asyncio.sleep(10)
        return "127.0.0.1"

    api.wait_for_running_with_ip.side_effect = never_running

    with pytest.raises(ProviderCommandError, match="0-second build timeout"):
        await _build(HetznerProvider(api, _settings()), "true", [])

    api.delete_server.assert_awaited_once_with("12345")


async def test_refresh_base_image_resolves_a_name_to_its_id():
    api = _api_mock()
    api.find_image_id.return_value = "161547269"
    provider = HetznerProvider(api, _settings())

    assert await provider.refresh_base_image("ubuntu-24.04") == "161547269"
    # An id names one image already.
    assert await provider.refresh_base_image("161547269") == "161547269"
    api.find_image_id.assert_awaited_once_with("ubuntu-24.04")


async def test_builders_are_found_by_their_label_and_the_service_label():
    api = _api_mock()
    api.find_server_names = AsyncMock(return_value=["template-0123"])

    assert await HetznerProvider(api, _settings()).find_builders() == ["template-0123"]
    api.find_server_names.assert_awaited_once_with("managed-by=drukbox,drukbox-template-builder")


async def test_delete_template_image_raises_not_found_for_a_missing_snapshot():
    api = _api_mock()
    api.delete_image.side_effect = HetznerNotFoundError("gone")
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderNotFoundError):
        await provider.delete_template_image("777")


async def test_the_build_timeout_does_not_cancel_the_snapshot(builder, monkeypatch):
    monkeypatch.setattr(get_settings(), "template_build_timeout", 0)
    api = _builder_api_mock()

    async def slow_snapshot(server_id: str, **kwargs: Any) -> str:
        await asyncio.sleep(0.05)
        return "777"

    api.create_snapshot.side_effect = slow_snapshot

    assert await _build(HetznerProvider(api, _settings()), "true", []) == "777"
    api.delete_server.assert_awaited_once_with("12345")
