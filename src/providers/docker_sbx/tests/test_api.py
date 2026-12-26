import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from providers.docker_sbx.api import SbxCLI
from providers.docker_sbx.exceptions import (
    DockerSbxNotFoundError,
    DockerSbxTransportError,
)


def _process(*, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> SimpleNamespace:
    return SimpleNamespace(
        returncode=returncode,
        communicate=AsyncMock(return_value=(stdout, stderr)),
    )


@pytest.fixture
def sbx(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    create = AsyncMock(return_value=_process())
    monkeypatch.setattr("providers.docker_sbx.api.asyncio.create_subprocess_exec", create)
    return create


async def test_create_sandbox_requests_the_shell_agent_with_explicit_sizing(sbx):
    await SbxCLI().create_sandbox(
        name="sb-test",
        template="drukbox/sbx-sandbox:latest",
        workspace="/var/lib/drukbox/sbx-workspaces/sb-test",
        cpus=4,
        memory="8g",
    )

    args = sbx.await_args_list[0].args
    # The `shell` agent makes the sandbox start the template entrypoint.
    # The workspace is the last positional argument.
    assert args[-2:] == ("shell", "/var/lib/drukbox/sbx-workspaces/sb-test")
    assert args[args.index("--template") + 1] == "drukbox/sbx-sandbox:latest"
    # Without the size flags, the daemon gives the sandbox all host CPUs
    # and half of the host memory.
    assert args[args.index("--cpus") + 1] == "4"
    assert args[args.index("--memory") + 1] == "8g"


async def test_run_bootstrap_feeds_the_script_over_stdin_never_argv(sbx):
    process = _process()
    sbx.return_value = process

    script = "printf '%s\\n' 'API_TOKEN=s3cr3t' >> /etc/environment\n"
    await SbxCLI().run_bootstrap("sb-test", script)

    # All processes can read argv through /proc. A caller secret must not
    # show in argv. The check examines each token for the substring.
    assert all("s3cr3t" not in arg for arg in sbx.await_args_list[0].args)
    assert sbx.await_args_list[0].kwargs["stdin"] == asyncio.subprocess.PIPE
    process.communicate.assert_awaited_once_with(script.encode())


async def test_set_secret_runs_the_command_at_each_use(sbx):
    await SbxCLI().set_secret("github", sandbox="sb-test", command="cat /v")

    assert sbx.await_args_list[0].args == (
        "sbx",
        "secret",
        "set",
        "github",
        "--sandbox",
        "sb-test",
        "--command",
        "cat /v",
        "--refresh",
        "on-demand",
    )


async def test_set_custom_secret_names_every_host_of_the_service(sbx):
    await SbxCLI().set_custom_secret(
        sandbox="sb-test",
        hosts=["api.github.com", "github.com"],
        env="GH_TOKEN",
        placeholder="drk.a.github.b",
        command="cat /secrets/sb-test/github",
    )

    assert sbx.await_args_list[0].args == (
        "sbx",
        "secret",
        "set-custom",
        "--sandbox",
        "sb-test",
        "--host",
        "api.github.com",
        "--host",
        "github.com",
        "--env",
        "GH_TOKEN",
        "--placeholder",
        "drk.a.github.b",
        "--command",
        "cat /secrets/sb-test/github",
    )


LISTING = """SCOPE  TYPE  NAME  SECRET
sb-test  service  github  (stored)

CUSTOM SECRETS
SCOPE  TARGETS  ENV  PLACEHOLDER  SECRET
sb-test  api.anthropic.com, mcp-proxy.anthropic.com  ANTHROPIC_AUTH_TOKEN  drk.0123.anthropic.abc  cmd (on-demand)
sb-test  api.acme.test, acme.example  ACME_TOKEN  drk.0123.acme.def  cmd (on-demand)
"""  # noqa: E501


async def test_custom_placeholders_reads_the_placeholder_of_each_custom_row(sbx):
    sbx.return_value = _process(stdout=LISTING.encode())

    placeholders = await SbxCLI().custom_placeholders(sandbox="sb-test")

    assert sbx.await_args_list[0].args == ("sbx", "secret", "ls", "--sandbox", "sb-test")
    assert placeholders == ["drk.0123.anthropic.abc", "drk.0123.acme.def"]


async def test_custom_placeholders_of_an_empty_scope(sbx):
    sbx.return_value = _process(stdout=b'No secrets found for scope "sb-test".\n')

    assert await SbxCLI().custom_placeholders(sandbox="sb-test") == []


async def test_sandboxes_reads_the_listing(sbx):
    listing = b'[{"name": "sb-a"}, {"name": "sb-b"}]'
    sbx.return_value = _process(stdout=listing)

    assert await SbxCLI().sandboxes() == [{"name": "sb-a"}, {"name": "sb-b"}]


async def test_sandboxes_treats_a_null_list_as_empty(sbx):
    # Go writes an empty list as null. An unused daemon shows null.
    sbx.return_value = _process(stdout=b"null")

    assert await SbxCLI().sandboxes() == []


async def test_check_ssh_endpoint_accepts_the_daemon_banner(sbx):
    sbx.return_value = _process(stdout=b"SSH-2.0-Go\r\n")

    await SbxCLI().check_ssh_endpoint()

    assert sbx.await_args_list[0].args[:3] == ("sbx", "ssh", "proxy")


async def test_check_ssh_endpoint_reports_an_endpoint_the_cli_sees_as_off(sbx):
    disabled = b"error: the sandboxd SSH endpoint is disabled; restart sandboxd after enabling it"
    sbx.return_value = _process(returncode=1, stderr=disabled)

    with pytest.raises(DockerSbxTransportError, match="SSH endpoint is disabled"):
        await SbxCLI().check_ssh_endpoint()


async def test_check_ssh_endpoint_rejects_output_without_a_banner(sbx):
    sbx.return_value = _process(stdout=b"")

    with pytest.raises(DockerSbxTransportError, match="no SSH banner"):
        await SbxCLI().check_ssh_endpoint()


async def test_remove_sandbox_forces_removal_of_an_attached_sandbox(sbx):
    await SbxCLI().remove_sandbox("sb-test")

    # Without --force, the CLI asks for confirmation. It also refuses a
    # sandbox that has an open SSH session.
    assert sbx.await_args_list[0].args == ("sbx", "rm", "--force", "sb-test")


async def test_missing_sandbox_maps_to_not_found(sbx):
    sbx.return_value = _process(
        returncode=1,
        stderr=b"Error: sandbox 'sb-test' not found (run 'sbx ls' to see your sandboxes)",
    )

    with pytest.raises(DockerSbxNotFoundError):
        await SbxCLI().remove_sandbox("sb-test")


async def test_template_load_and_removal_address_the_sbx_image_store(sbx):
    await SbxCLI().load_template(Path("/tmp/template.tar"))
    await SbxCLI().remove_template("drukbox-template:123456789abc")

    assert [call.args for call in sbx.await_args_list] == [
        ("sbx", "template", "load", "/tmp/template.tar"),
        # Without --force, the CLI asks for confirmation.
        ("sbx", "template", "rm", "--force", "drukbox-template:123456789abc"),
    ]


async def test_missing_template_maps_to_not_found(sbx):
    sbx.return_value = _process(
        returncode=1,
        stderr=b"error: delete template: image not found: request failed: 404 Not Found: "
        b'no image "drukbox-template:missing"',
    )

    with pytest.raises(DockerSbxNotFoundError):
        await SbxCLI().remove_template("drukbox-template:missing")


async def test_stderr_merely_containing_not_found_stays_a_transport_error(sbx):
    # Only the CLI messages for a missing sandbox or template map to not-found. If an
    # auth error maps to not-found, delete_vm removes the record and the
    # workspace of a live sandbox.
    sbx.return_value = _process(
        returncode=1, stderr=b"Error: credentials not found; run 'sbx login'"
    )

    with pytest.raises(DockerSbxTransportError):
        await SbxCLI().remove_sandbox("sb-test")


async def test_missing_sbx_binary_maps_to_transport_error(sbx):
    sbx.side_effect = FileNotFoundError("sbx")

    with pytest.raises(DockerSbxTransportError, match="could not be started"):
        await SbxCLI().sandboxes()
