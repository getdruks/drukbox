import asyncio
import email
import email.policy
import functools
import json
import shlex
import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncssh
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
from providers.setup_script import TAILSCALE_INSTALL
from providers.ssh_keys import generate_ed25519_keypair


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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_create_vm_deletes_key_when_create_server_fails():
    api = _api_mock()
    api.create_server.side_effect = HetznerTransportError("boom")
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderTransportError):
        await provider.create_vm(
            name="sb-test", image="ubuntu-24.04", env={}, setup_script="echo hi"
        )
    api.delete_ssh_key.assert_awaited_once_with("drukbox-sb-test")


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_create_vm_as_root_sends_the_script_alone():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    await provider.create_vm(name="sb-test", image="ubuntu-24.04", env={}, setup_script="echo hi")

    assert api.create_server.await_args.kwargs["user_data"] == "#!/bin/sh\necho hi"


@pytest.mark.asyncio
async def test_delete_vm_deletes_server_and_key():
    api = _api_mock()
    api.find_server_id_by_name.return_value = "12345"
    provider = HetznerProvider(api, _settings())

    await provider.delete_vm("sb-test")

    api.delete_server.assert_awaited_once_with("12345")
    api.delete_ssh_key.assert_awaited_once_with("drukbox-sb-test")


@pytest.mark.asyncio
async def test_delete_vm_raises_not_found_when_server_missing():
    api = _api_mock()
    api.find_server_id_by_name.return_value = None
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderNotFoundError):
        await provider.delete_vm("sb-missing")
    api.delete_server.assert_not_called()


@pytest.mark.asyncio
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


class AnyKey(asyncssh.SSHServer):
    """Stands in for a builder: accepts any key."""

    def begin_auth(self, username: str) -> bool:
        return True

    def public_key_auth_supported(self) -> bool:
        return True

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        return True


# Commands that would change this machine, or that it lacks, succeed without running.
TAILSCALE_INSTALL_COMMAND = (
    f"sh -c {shlex.quote(TAILSCALE_INSTALL)}"
    " && systemctl stop tailscaled && rm -rf /var/lib/tailscale"
)
REMOVE_HOST_KEYS_COMMAND = "rm -f /etc/ssh/ssh_host_* && sync"
SKIPPED_COMMANDS = {
    "cloud-init status --wait",
    "rm -f /root/.ssh/authorized_keys",
    TAILSCALE_INSTALL_COMMAND,
    REMOVE_HOST_KEYS_COMMAND,
}


@pytest.fixture
def builder_host_key(monkeypatch) -> tuple[str, str]:
    """The host key pair the build gives its builder: every key the build mints is this one."""
    key = generate_ed25519_keypair()
    monkeypatch.setattr("providers.hetzner.provider.generate_ed25519_keypair", lambda: key)
    return key


@pytest.fixture
async def builder(monkeypatch, builder_host_key):
    """Serves the builder's host key, runs each command the build sends on this
    machine, and keeps their list."""
    commands: list[str] = []

    async def run_locally(process: asyncssh.SSHServerProcess) -> None:
        command = process.command or ""
        commands.append(command)
        if command in SKIPPED_COMMANDS:
            process.exit(0)
            return
        local = await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await process.redirect(stdin=local.stdin, stdout=local.stdout, stderr=local.stderr)
        process.exit(await local.wait())
        await process.wait_closed()

    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.import_private_key(builder_host_key[0])],
        server_factory=AnyKey,
        process_factory=run_locally,
        encoding=None,
    )
    monkeypatch.setattr(
        "providers.hetzner.builder.asyncssh.connect",
        functools.partial(asyncssh.connect, port=server.get_port()),
    )
    yield commands
    server.close()


def _builder_api_mock():
    api = _api_mock()
    api.wait_for_running_with_ip.return_value = "127.0.0.1"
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


@pytest.mark.asyncio
async def test_build_template_image_runs_the_script_and_snapshots_the_builder(
    builder, builder_host_key, tmp_path
):
    api = _builder_api_mock()
    provider = HetznerProvider(api, _settings())
    marker = tmp_path / "installed"
    steps: list[str] = []

    image = await _build(provider, f"echo installing\ntouch {marker}\n", steps)

    assert image == "777"
    assert marker.exists()
    assert builder.index("rm -f /root/.ssh/authorized_keys") < builder.index("sync")
    server_kwargs = api.create_server.await_args.kwargs
    assert server_kwargs["image"] == "161547269"
    user_data = server_kwargs["user_data"]
    assert user_data.startswith("#cloud-config\n")
    assert json.loads(user_data.removeprefix("#cloud-config\n")) == {
        "ssh_keys": {
            "ed25519_private": builder_host_key[0],
            "ed25519_public": builder_host_key[1],
        }
    }
    assert builder.index("sync") < builder.index(REMOVE_HOST_KEYS_COMMAND)
    assert builder[-1] == REMOVE_HOST_KEYS_COMMAND
    builder_name = server_kwargs["name"]
    assert server_kwargs["ssh_key_name"] == f"drukbox-{builder_name}"
    api.power_off.assert_awaited_once_with("12345")
    api.create_snapshot.assert_awaited_once_with(
        "12345", description="python tools", labels={"managed-by": "drukbox"}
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


@pytest.mark.asyncio
async def test_a_tailnet_template_installs_tailscale_before_the_script(builder):
    provider = HetznerProvider(_builder_api_mock(), _settings(tailnet=True))
    steps: list[str] = []

    await _build(provider, "echo installing\n", steps)

    assert builder.index(TAILSCALE_INSTALL_COMMAND) < builder.index("mktemp")
    assert steps.index("installing Tailscale") < steps.index("running setup script")


@pytest.mark.asyncio
async def test_a_template_off_the_tailnet_has_no_tailscale(builder):
    await _build(HetznerProvider(_builder_api_mock(), _settings()), "echo installing\n", [])

    assert TAILSCALE_INSTALL_COMMAND not in builder


@pytest.mark.asyncio
async def test_a_command_that_reads_stdin_does_not_swallow_the_script(builder, tmp_path):
    marker = tmp_path / "installed"

    await _build(HetznerProvider(_builder_api_mock(), _settings()), f"cat\ntouch {marker}\n", [])

    assert marker.exists()


@pytest.mark.asyncio
async def test_build_template_image_fails_with_the_script_output_and_deletes_the_builder(
    builder,
):
    api = _builder_api_mock()
    provider = HetznerProvider(api, _settings())
    steps: list[str] = []

    with pytest.raises(ProviderCommandError, match="status 3") as raised:
        await _build(provider, "echo fetching\necho 'E: no such package' >&2\nexit 3\n", steps)

    assert "fetching\nE: no such package" in str(raised.value)
    assert steps[-1] == "running setup script: E: no such package"
    api.power_off.assert_not_awaited()
    api.create_snapshot.assert_not_awaited()
    builder_name = api.create_server.await_args.kwargs["name"]
    api.delete_ssh_key.assert_awaited_once_with(f"drukbox-{builder_name}")
    api.delete_server.assert_awaited_once_with("12345")


@pytest.mark.asyncio
async def test_a_failed_builder_delete_keeps_the_snapshot(builder):
    api = _builder_api_mock()
    api.delete_server.side_effect = HetznerTransportError("locked")

    assert await _build(HetznerProvider(api, _settings()), "true", []) == "777"


@pytest.mark.asyncio
async def test_a_failed_builder_delete_keeps_the_script_error(builder):
    api = _builder_api_mock()
    api.delete_server.side_effect = HetznerTransportError("locked")

    with pytest.raises(ProviderCommandError, match="status 3"):
        await _build(HetznerProvider(api, _settings()), "exit 3", [])


@pytest.mark.asyncio
async def test_build_template_image_deletes_the_key_when_the_builder_never_boots():
    api = _builder_api_mock()
    api.create_server.side_effect = HetznerTransportError("no capacity")
    api.find_server_id_by_name.return_value = None

    with pytest.raises(ProviderTransportError, match="no capacity"):
        await _build(HetznerProvider(api, _settings()), "true", [])

    api.delete_ssh_key.assert_awaited_once()
    api.delete_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_template_image_fails_when_ssh_never_answers(monkeypatch):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    monkeypatch.setattr(
        "providers.hetzner.builder.asyncssh.connect",
        functools.partial(asyncssh.connect, port=port),
    )
    api = _builder_api_mock()
    provider = HetznerProvider(api, _settings(bootstrap_ssh_timeout_seconds=0))

    with pytest.raises(ProviderTransportError, match="could not reach template builder"):
        await _build(provider, "true", [])

    api.delete_server.assert_awaited_once_with("12345")


@pytest.mark.asyncio
async def test_build_template_image_refuses_a_builder_with_another_host_key(monkeypatch):
    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        server_factory=AnyKey,
    )
    monkeypatch.setattr(
        "providers.hetzner.builder.asyncssh.connect",
        functools.partial(asyncssh.connect, port=server.get_port()),
    )
    api = _builder_api_mock()
    provider = HetznerProvider(api, _settings(bootstrap_ssh_timeout_seconds=0))

    try:
        with pytest.raises(ProviderTransportError, match="Host key"):
            await _build(provider, "true", [])
    finally:
        server.close()

    api.create_snapshot.assert_not_awaited()
    builder_name = api.create_server.await_args.kwargs["name"]
    api.delete_ssh_key.assert_awaited_once_with(f"drukbox-{builder_name}")
    api.delete_server.assert_awaited_once_with("12345")


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_refresh_base_image_resolves_a_name_to_its_id():
    api = _api_mock()
    api.find_image_id.return_value = "161547269"
    provider = HetznerProvider(api, _settings())

    assert await provider.refresh_base_image("ubuntu-24.04") == "161547269"
    api.find_image_id.assert_awaited_once_with("ubuntu-24.04")


@pytest.mark.asyncio
async def test_refresh_base_image_keeps_an_id():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    assert await provider.refresh_base_image("161547269") == "161547269"
    api.find_image_id.assert_not_called()


@pytest.mark.asyncio
async def test_delete_template_image_deletes_the_snapshot():
    api = _api_mock()
    provider = HetznerProvider(api, _settings())

    await provider.delete_template_image("777")

    api.delete_image.assert_awaited_once_with("777")


@pytest.mark.asyncio
async def test_delete_template_image_raises_not_found_for_a_missing_snapshot():
    api = _api_mock()
    api.delete_image.side_effect = HetznerNotFoundError("gone")
    provider = HetznerProvider(api, _settings())

    with pytest.raises(ProviderNotFoundError):
        await provider.delete_template_image("777")


@pytest.mark.asyncio
async def test_the_build_timeout_does_not_cancel_the_snapshot(monkeypatch):
    monkeypatch.setattr(get_settings(), "template_build_timeout", 0)
    monkeypatch.setattr("providers.hetzner.provider.set_up_builder", AsyncMock())
    api = _builder_api_mock()

    async def slow_snapshot(server_id: str, **kwargs: Any) -> str:
        await asyncio.sleep(0.05)
        return "777"

    api.create_snapshot.side_effect = slow_snapshot

    assert await _build(HetznerProvider(api, _settings()), "true", []) == "777"
    api.delete_server.assert_awaited_once_with("12345")
