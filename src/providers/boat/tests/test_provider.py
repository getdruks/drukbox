import asyncio
import json
import shlex
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from core.settings import get_settings
from providers import exceptions
from providers.boat.api import BoatAPI
from providers.boat.provider import BoatProvider
from providers.boat.settings import BoatSettings
from providers.registry import get_provider_names
from providers.setup_script import TAILSCALE_INSTALL
from providers.ssh_keys import generate_ed25519_keypair
from providers.tests.builder import Builder

BASE = "https://boat.dev/api/v1"
SANDBOX = "bx_23456789"
_, HOST_KEY = generate_ed25519_keypair()
real_sleep = asyncio.sleep


async def yield_to_loop(seconds: float) -> None:
    await real_sleep(0)


@pytest.fixture
async def provider() -> AsyncIterator[BoatProvider]:
    settings = BoatSettings(api_token="test-token")
    instance = BoatProvider(BoatAPI(settings), settings, service_label="test")
    yield instance
    await instance.aclose()


@pytest.fixture
def sandbox(respx_mock: respx.MockRouter) -> dict[str, respx.Route]:
    return {
        "create": respx_mock.post(f"{BASE}/sandboxes").respond(
            202, json={"sandbox": {"id": SANDBOX}}
        ),
        "list": respx_mock.get(f"{BASE}/sandboxes").respond(200, json={"sandboxes": []}),
        "ready": respx_mock.get(f"{BASE}/sandboxes/{SANDBOX}").respond(
            200, json={"sandbox": {"state": "ready", "archiveAfter": None}}
        ),
        "command": respx_mock.post(f"{BASE}/sandboxes/{SANDBOX}/commands").respond(
            200, json={"success": True, "timedOut": False, "exitCode": 0}
        ),
        "ssh": respx_mock.post(f"{BASE}/sandboxes/{SANDBOX}/sshkey").respond(
            200, json={"machineIp": "203.0.113.10", "sshUser": "user", "hostKey": HOST_KEY}
        ),
        "delete": respx_mock.delete(f"{BASE}/sandboxes/{SANDBOX}").respond(202, json={}),
    }


@pytest.mark.respx(assert_all_called=False)
async def test_provision_uses_isolated_account_environment_and_direct_ssh(provider, sandbox):
    result = await provider.create_vm(name="host-1", image="default", env={"APP_MODE": "test"})
    assert result.name == "host-1"
    assert result.provider_id == SANDBOX
    assert (result.ssh_host, result.ssh_port, result.ssh_username) == ("203.0.113.10", 22, "user")
    assert result.private_key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    create = sandbox["create"].calls.last.request
    assert json.loads(create.content) == {
        "name": "test:host-1",
        "type": "default",
        "ttlSeconds": None,
        "noEnv": True,
        "snapshots": False,
    }
    assert create.headers["Authorization"] == "Bearer test-token"
    assert create.headers["Idempotency-Key"]
    assert sandbox["command"].call_count == 1
    command = json.loads(sandbox["command"].calls.last.request.content)
    assert command["timeoutSeconds"] == 120
    assert command["command"] == """sudo -n bash -e -c 'eval "$(cat)"'"""
    assert "APP_MODE=test" in command["stdin"]
    assert "/etc/environment" in command["stdin"]
    assert "tailscale" not in command["stdin"]
    assert "PRIVATE KEY" not in sandbox["ssh"].calls.last.request.content.decode()
    assert not sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_tailnet_bootstrap_has_time_to_install_tailscale(provider, sandbox):
    provider.tailnet = True
    await provider.create_vm(
        name="host-1",
        image="default",
        env={"TAILSCALE_AUTHKEY": "tskey-test"},
        setup_script="#!/usr/bin/env bash\ntailscale up --ssh",
    )
    assert sandbox["command"].call_count == 1
    bootstrap = json.loads(sandbox["command"].calls.last.request.content)
    assert bootstrap["timeoutSeconds"] == 600
    assert "TAILSCALE_AUTHKEY=tskey-test" in bootstrap["stdin"]
    assert "tailscale up --ssh" in bootstrap["stdin"]
    # Boat keeps the text of a command in the sandbox's history.
    assert "tskey-test" not in bootstrap["command"]


@pytest.mark.respx(assert_all_called=False)
async def test_named_snapshot_and_forwarded_ssh_endpoint(provider, sandbox):
    sandbox["ssh"].respond(
        200,
        json={
            "machineIp": None,
            "sshEndpoint": "203.0.113.20:22001",
            "sshUser": "user",
            "hostKey": HOST_KEY,
        },
    )
    result = await provider.create_vm(name="host-1", image="agent-base", instance_type="large")
    assert (result.ssh_host, result.ssh_port) == ("203.0.113.20", 22001)
    body = json.loads(sandbox["create"].calls.last.request.content)
    assert body["from"] == "agent-base"
    assert body["type"] == "large"


@pytest.mark.respx(assert_all_called=False)
@pytest.mark.parametrize("state", ["error", "cancelled", "archived"])
async def test_failed_provision_is_deleted(provider, sandbox, state):
    sandbox["ready"].respond(200, json={"sandbox": {"state": state}})
    with pytest.raises(exceptions.ProviderCommandError):
        await provider.create_vm(name="host-1", image="default")
    assert sandbox["delete"].called
    assert not sandbox["command"].called


@pytest.mark.respx(assert_all_called=False)
async def test_ready_wait_is_bounded(provider, sandbox):
    provider.settings.provision_timeout = 0.01
    sandbox["ready"].respond(200, json={"sandbox": {"state": "provisioning"}})
    with pytest.raises(exceptions.ProviderCommandError):
        await provider.create_vm(name="host-1", image="default")
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_platform_timeout_is_not_silently_accepted(provider, sandbox):
    sandbox["ready"].respond(
        200, json={"sandbox": {"state": "ready", "archiveAfter": "2026-10-04T18:00:00Z"}}
    )
    with pytest.raises(exceptions.ProviderCommandError):
        await provider.create_vm(name="host-1", image="default")
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_bootstrap_failure_does_not_return_a_host_or_leak_output(provider, sandbox):
    sandbox["command"].respond(
        200, json={"success": False, "exitCode": 1, "timedOut": False, "stderr": "sensitive-output"}
    )
    with pytest.raises(exceptions.ProviderCommandError) as error:
        await provider.create_vm(name="host-1", image="default")
    assert "sensitive-output" not in str(error.value)
    assert sandbox["delete"].called


async def test_unknown_instance_type_fails_before_allocation(provider, respx_mock):
    with pytest.raises(exceptions.ProviderCommandError):
        await provider.create_vm(name="host-1", image="default", instance_type="invalid")
    assert not respx_mock.calls


@pytest.mark.respx(assert_all_called=False)
async def test_missing_ssh_address_is_deleted(provider, sandbox):
    sandbox["ssh"].respond(200, json={"machineIp": None, "sshUser": "user"})
    with pytest.raises(exceptions.ProviderCommandError):
        await provider.create_vm(name="host-1", image="default")
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_host_needs_no_host_key_from_boat(provider, sandbox):
    sandbox["ssh"].respond(200, json={"machineIp": "203.0.113.10", "sshUser": "user"})
    result = await provider.create_vm(name="host-1", image="default")
    assert result.ssh_host == "203.0.113.10"
    assert not sandbox["delete"].called


async def test_delete_follows_pagination_and_confirms_exact_resource(provider, respx_mock):
    listing = respx_mock.get(f"{BASE}/sandboxes").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "sandboxes": [{"name": "another", "id": "other"}],
                    "pageInfo": {"hasMore": True, "nextCursor": "next"},
                },
            ),
            httpx.Response(200, json={"sandboxes": [{"name": "test:host-1", "id": SANDBOX}]}),
        ]
    )
    deletion = respx_mock.delete(f"{BASE}/sandboxes/{SANDBOX}").respond(202, json={})
    await provider.delete_vm("host-1")
    assert listing.calls.last.request.url.params["cursor"] == "next"
    assert deletion.calls.last.request.headers["X-Ascii-Confirm-Delete"] == SANDBOX


async def test_missing_sandbox_raises_neutral_error(provider, respx_mock):
    respx_mock.get(f"{BASE}/sandboxes").respond(200, json={"sandboxes": []})
    with pytest.raises(exceptions.ProviderNotFoundError):
        await provider.delete_vm("host-1")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, exceptions.ProviderAuthError),
        (403, exceptions.ProviderAuthError),
        (404, exceptions.ProviderNotFoundError),
        (400, exceptions.ProviderCommandError),
        (429, exceptions.ProviderTransportError),
        (503, exceptions.ProviderTransportError),
    ],
)
async def test_http_failures_are_typed_and_do_not_echo_response(
    provider, respx_mock, status, error
):
    respx_mock.get(f"{BASE}/sandboxes").respond(status, text="secret-value")
    with pytest.raises(error) as caught:
        await provider.diagnose()
    assert "secret-value" not in str(caught.value)


async def test_diagnose_is_read_only(provider, respx_mock):
    route = respx_mock.get(f"{BASE}/sandboxes").respond(200, json={"sandboxes": []})
    assert "succeeded" in await provider.diagnose()
    assert route.calls.last.request.url.params["limit"] == "1"


async def test_transport_failure_is_typed(provider, respx_mock):
    respx_mock.get(f"{BASE}/sandboxes").mock(side_effect=httpx.ReadTimeout("secret-value"))
    with pytest.raises(exceptions.ProviderTransportError, match="transport failed"):
        await provider.diagnose()


async def test_allocation_retry_reuses_idempotency_key_and_body(provider, respx_mock):
    create = respx_mock.post(f"{BASE}/sandboxes").mock(
        side_effect=[
            httpx.ReadTimeout("response lost"),
            httpx.Response(202, json={"sandbox": {"id": SANDBOX}}),
        ]
    )
    with patch("providers.boat.api.asyncio.sleep", new_callable=AsyncMock):
        result = await provider.api.create_sandbox(
            "test:host-1", image="default", instance_type="small"
        )
    assert result == SANDBOX
    first, second = (call.request for call in create.calls)
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert first.content == second.content


@pytest.mark.parametrize("body", ["not-json", "[]"])
async def test_invalid_response_is_typed(provider, respx_mock, body):
    respx_mock.get(f"{BASE}/sandboxes").respond(200, text=body)
    with pytest.raises(exceptions.ProviderTransportError):
        await provider.diagnose()


def test_provider_is_registered():
    assert "boat" in get_provider_names()


async def test_close_releases_http_client(provider):
    with patch.object(provider.api, "aclose", new_callable=AsyncMock) as close:
        await provider.aclose()
    close.assert_awaited_once()


@pytest.fixture
def snapshot(respx_mock: respx.MockRouter) -> dict[str, respx.Route]:
    return {
        "save": respx_mock.post(f"{BASE}/saved-snapshots").respond(
            202, json={"status": "saving", "snapshot": {"status": "saving"}}
        ),
        "get": respx_mock.get(url__startswith=f"{BASE}/saved-snapshots/").mock(
            side_effect=[
                httpx.Response(200, json={"snapshot": {"status": "saving"}}),
                httpx.Response(200, json={"snapshot": {"status": "ready"}}),
            ]
        ),
        "delete": respx_mock.delete(url__startswith=f"{BASE}/saved-snapshots/").respond(
            200, json={"status": "deleted"}
        ),
    }


async def build(
    provider: BoatProvider,
    builder: Builder,
    steps: list[str],
    setup_script: str = "apt-get install -y nodejs",
) -> str:
    async def record_step(step: str) -> None:
        steps.append(step)

    with (
        patch("providers.boat.provider.asyncssh.connect", builder.connect),
        # A poll yields to the loop, so a timeout can still fire.
        patch("providers.boat.api.asyncio.sleep", AsyncMock(side_effect=yield_to_loop)),
    ):
        return await provider.build_template_image(
            base_image="default",
            setup_script=setup_script,
            label="Node tools",
            record_step=record_step,
        )


@pytest.mark.respx(assert_all_called=False)
async def test_template_build_saves_a_snapshot_of_the_set_up_builder(provider, sandbox, snapshot):
    builder = Builder(["installing nodejs"])
    steps: list[str] = []
    image = await build(provider, builder, steps)

    assert image.startswith("test-node-tools-")
    assert len(image) <= 63
    create = json.loads(sandbox["create"].calls.last.request.content)
    assert create["snapshots"] is True
    assert "from" not in create
    assert create["name"].startswith("test:template-builder:")
    builder_key = json.loads(sandbox["ssh"].calls.last.request.content)["key"].split()[1]
    assert builder.commands == [
        f"sed -i '\\|{builder_key}|d' ~/.ssh/authorized_keys",
        "mktemp",
        "cat > /tmp/tmp.abc",
        "sudo sh /tmp/tmp.abc < /dev/null; status=$?; rm -f /tmp/tmp.abc; exit $status",
        "sudo sync",
    ]
    assert builder.uploads == ["apt-get install -y nodejs"]
    connection = builder.connections[0]
    assert connection["host"] == "203.0.113.10"
    assert connection["username"] == "user"
    pinned = connection["known_hosts"][0][0].export_public_key().decode()
    assert pinned.split()[:2] == HOST_KEY.split()[:2]
    assert not sandbox["command"].called
    assert json.loads(snapshot["save"].calls.last.request.content) == {
        "sandboxId": SANDBOX,
        "name": image,
    }
    assert snapshot["get"].calls.last.request.url.path.endswith(f"/saved-snapshots/{image}")
    assert steps == [
        "creating builder sandbox",
        "running setup script",
        "running setup script: installing nodejs",
        "saving snapshot",
    ]
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_tailnet_template_installs_tailscale_before_the_script(provider, sandbox, snapshot):
    provider.tailnet = True
    builder = Builder([])
    steps: list[str] = []
    await build(provider, builder, steps)

    install = (
        f"sudo sh -c {shlex.quote(TAILSCALE_INSTALL)}"
        " && sudo systemctl stop tailscaled && sudo rm -rf /var/lib/tailscale"
    )
    assert builder.commands.index(install) < builder.commands.index("mktemp")
    assert steps.index("installing Tailscale") < steps.index("running setup script")


@pytest.mark.respx(assert_all_called=False)
async def test_template_names_differ_by_setup_script(provider, sandbox, snapshot):
    snapshot["get"].mock(return_value=httpx.Response(200, json={"snapshot": {"status": "ready"}}))
    first = await build(provider, Builder([]), [])
    second = await build(provider, Builder([]), [], setup_script="apt-get install -y python3")
    assert first != second


@pytest.mark.respx(assert_all_called=False)
async def test_failed_setup_reports_its_output_and_deletes_the_builder(provider, sandbox, snapshot):
    builder = Builder(["fetching", "E: Unable to locate package nodejs"], returncode=100)
    steps: list[str] = []
    with pytest.raises(exceptions.ProviderCommandError) as error:
        await build(provider, builder, steps)
    assert "status 100" in str(error.value)
    assert "E: Unable to locate package nodejs" in str(error.value)
    assert steps[-1] == "running setup script: E: Unable to locate package nodejs"
    assert not snapshot["save"].called
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_failed_save_fails_the_build_and_deletes_the_builder(provider, sandbox, snapshot):
    snapshot["get"].mock(
        return_value=httpx.Response(
            200, json={"snapshot": {"status": "failed", "error": "capture failed"}}
        )
    )
    with pytest.raises(exceptions.ProviderCommandError, match="capture failed"):
        await build(provider, Builder([]), [])
    assert sandbox["delete"].called
    assert snapshot["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_save_still_running_at_the_timeout_is_logged_by_name(
    provider, sandbox, snapshot, caplog
):
    provider.api.settings.snapshot_timeout = 0.01
    snapshot["get"].mock(return_value=httpx.Response(200, json={"snapshot": {"status": "saving"}}))
    snapshot["delete"].respond(409, json={"code": "save_in_progress"})
    with pytest.raises(exceptions.ProviderCommandError, match="did not become ready"):
        await build(provider, Builder([]), [])
    assert snapshot["delete"].called
    assert "Boat snapshot of a failed save was not deleted: name=test-node-tools-" in caplog.text
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_the_build_timeout_does_not_cancel_the_save(provider, sandbox, snapshot, monkeypatch):
    monkeypatch.setattr(get_settings(), "template_build_timeout", 0.05)

    async def slow_save(request: httpx.Request) -> httpx.Response:
        await real_sleep(0.1)
        return httpx.Response(202, json={"status": "saving", "snapshot": {"status": "saving"}})

    snapshot["save"].mock(side_effect=slow_save)
    image = await build(provider, Builder([]), [])
    assert image.startswith("test-node-tools-")
    assert not snapshot["delete"].called
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_timeout_during_creation_finds_the_builder_by_name(
    provider, sandbox, snapshot, monkeypatch
):
    monkeypatch.setattr(get_settings(), "template_build_timeout", 0.05)
    names: list[str] = []

    async def slow_create(request: httpx.Request) -> httpx.Response:
        names.append(json.loads(request.content)["name"])
        await real_sleep(1)
        return httpx.Response(202, json={"sandbox": {"id": SANDBOX}})

    sandbox["create"].mock(side_effect=slow_create)
    sandbox["list"].mock(
        side_effect=lambda request: httpx.Response(
            200, json={"sandboxes": [{"name": names[0], "id": SANDBOX}]}
        )
    )
    with pytest.raises(exceptions.ProviderCommandError, match=r"0\.05-second build timeout"):
        await build(provider, Builder([]), [])
    assert sandbox["delete"].called
    assert not snapshot["save"].called


@pytest.mark.respx(assert_all_called=False)
async def test_failed_builder_allocation_fails_the_build(provider, sandbox, snapshot, caplog):
    sandbox["create"].respond(400, json={"code": "invalid_request"})
    with pytest.raises(exceptions.ProviderCommandError, match="invalid_request"):
        await build(provider, Builder([]), [])
    assert sandbox["list"].called
    assert not caplog.records
    assert not sandbox["delete"].called
    assert not snapshot["save"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_failed_builder_cleanup_is_logged_and_keeps_the_snapshot(
    provider, sandbox, snapshot, caplog
):
    sandbox["delete"].respond(503, json={})
    image = await build(provider, Builder([]), [])
    assert image.startswith("test-node-tools-")
    assert "Boat template builder was not deleted: name=test:template-builder:" in caplog.text


@pytest.mark.respx(assert_all_called=False)
async def test_save_without_the_plan_fails_the_build_and_deletes_the_builder(
    provider, sandbox, snapshot
):
    snapshot["save"].respond(
        403, json={"code": "plan_required", "message": "secret-value", "error": {}}
    )
    with pytest.raises(exceptions.ProviderCommandError) as error:
        await build(provider, Builder([]), [])
    assert "HTTP 403 plan_required" in str(error.value)
    assert "secret-value" not in str(error.value)
    assert sandbox["delete"].called


@pytest.mark.respx(assert_all_called=False)
async def test_a_save_whose_response_is_lost_deletes_the_snapshot(provider, sandbox, snapshot):
    snapshot["save"].mock(side_effect=httpx.ReadTimeout("response lost"))
    with pytest.raises(exceptions.ProviderCommandError, match="transport failed"):
        await build(provider, Builder([]), [])
    assert snapshot["delete"].called
    assert sandbox["delete"].called


async def test_builders_are_found_and_deleted_by_name(provider, respx_mock):
    respx_mock.get(f"{BASE}/sandboxes").respond(
        200,
        json={
            "sandboxes": [
                {"name": "test:host-1", "id": "bx_host"},
                {"name": "other:template-builder:abc", "id": "bx_other"},
                {"name": "test:template-builder:abc", "id": SANDBOX},
            ]
        },
    )
    deletion = respx_mock.delete(f"{BASE}/sandboxes/{SANDBOX}").respond(202, json={})
    assert await provider.find_builders() == ["template-builder:abc"]
    await provider.delete_vm("template-builder:abc")
    assert deletion.called


@pytest.mark.respx(assert_all_called=False)
async def test_unreachable_builder_fails_the_build_and_deletes_it(provider, sandbox, snapshot):
    builder = Builder([])
    builder.connect = MagicMock(side_effect=OSError("connection refused"))
    with pytest.raises(exceptions.ProviderTransportError):
        await build(provider, builder, [])
    assert sandbox["delete"].called


async def test_base_image_is_used_as_is(provider):
    assert await provider.refresh_base_image("default") == "default"


async def test_template_delete_removes_the_saved_snapshot(provider, respx_mock):
    route = respx_mock.delete(f"{BASE}/saved-snapshots/test-node-tools-0123").respond(
        200, json={"name": "test-node-tools-0123", "status": "deleted"}
    )
    await provider.delete_template_image("test-node-tools-0123")
    assert route.called


async def test_missing_saved_snapshot_raises_neutral_not_found(provider, respx_mock):
    respx_mock.delete(f"{BASE}/saved-snapshots/gone").respond(404, json={})
    with pytest.raises(exceptions.ProviderNotFoundError):
        await provider.delete_template_image("gone")
