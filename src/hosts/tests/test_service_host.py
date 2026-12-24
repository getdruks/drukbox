"""Hosts that run a service: one command with one HTTP port, and no sshd."""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import func, select

from core.database import async_session_factory
from core.settings import get_settings
from host_secrets.placeholder import Placeholder
from hosts.models import Host, HostStatus
from hosts.service import HostService, utc_now
from providers.base import VMCreateResult
from providers.exceptions import ProviderTransportError

AUTH = {"Authorization": "Bearer service-token"}
SERVICE = {"command": ["app", "serve"], "port": 8000, "health_path": "/health"}
HEALTH = "http://127.0.0.1:49160/health"


async def _host_count() -> int:
    async with async_session_factory() as session:
        return await session.scalar(select(func.count()).select_from(Host)) or 0


@pytest.fixture
def started(monkeypatch) -> AsyncMock:
    """The docker provider starts the service and publishes its port on 49160."""
    create_service = AsyncMock(
        return_value=VMCreateResult(
            provider_id="sb-1",
            name="sb-1",
            ssh_username="",
            http_host="127.0.0.1",
            http_port=49160,
        )
    )
    monkeypatch.setattr("providers.docker.provider.DockerProvider.create_service", create_service)
    monkeypatch.setattr(
        "providers.docker.provider.DockerProvider.get_service_exit", AsyncMock(return_value=None)
    )
    return create_service


@respx.mock
async def test_a_host_with_a_service_is_active_when_its_health_path_answers(
    client, no_tailscale_settings, started, monkeypatch
):
    scan = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.scan_known_hosts", scan)
    monkeypatch.setattr("hosts.service.asyncio.sleep", AsyncMock())
    health = respx.get(HEALTH).mock(side_effect=[httpx.Response(503), httpx.Response(200)])

    response = await client.post(
        "/hosts",
        headers=AUTH,
        json={"provider": "docker", "image": "app:1", "env": {"NOTE": "a #1"}, "service": SERVICE},
    )

    assert response.status_code == 201
    host = response.json()
    assert host["status"] == "active"
    assert (host["external_ssh_host"], host["ssh_username"], host["known_hosts"]) == ("", "", "")
    assert "service" not in host
    assert health.call_count == 2
    scan.assert_not_awaited()
    assert started.await_args.kwargs == {
        "name": started.await_args.kwargs["name"],
        "image": "app:1",
        "env": {"NOTE": "a #1"},
        "command": ["app", "serve"],
        "port": 8000,
    }

    service = await client.get(f"/hosts/{host['id']}/service", headers=AUTH)

    assert service.json() == SERVICE | {"http_host": "127.0.0.1", "http_port": 49160}


@respx.mock
async def test_a_service_that_never_answers_fails_the_host_with_the_last_answer(
    no_tailscale_settings, started, monkeypatch
):
    monkeypatch.setattr(
        "providers.docker.provider.DockerProvider.service_ready_timeout_seconds", 0.0
    )
    respx.get(HEALTH).mock(return_value=httpx.Response(503))

    async with async_session_factory() as session:
        with pytest.raises(Exception, match="never answered 200 on /health: status 503"):
            await HostService(session).create_host(
                env={}, image="app:1", provider="docker", service=SERVICE
            )
        host = (await session.scalars(select(Host))).one()

    assert host.status == HostStatus.ERROR.value
    assert host.last_error.startswith("ServiceNotReadyError: ")


@respx.mock
async def test_a_service_that_stopped_fails_the_host_with_its_exit(
    no_tailscale_settings, started, monkeypatch
):
    monkeypatch.setattr(
        "providers.docker.provider.DockerProvider.get_service_exit",
        AsyncMock(return_value="exit code 3: no such file"),
    )
    respx.get(HEALTH).mock(side_effect=httpx.ConnectError("refused"))

    async with async_session_factory() as session:
        with pytest.raises(Exception, match="the service stopped: exit code 3: no such file"):
            await HostService(session).create_host(
                env={}, image="app:1", provider="docker", service=SERVICE
            )


@pytest.mark.parametrize(
    ("body", "status", "reason"),
    [
        ({"provider": "docker", "service": SERVICE}, 422, "names an image"),
        # Three paths that httpx cannot put into a URL.
        *(
            (
                {
                    "provider": "docker",
                    "image": "app:1",
                    "service": SERVICE | {"health_path": path},
                },
                422,
                "health_path",
            )
            for path in ("/x\n", "/health?deep=1", "/health#top")
        ),
        (
            {"provider": "docker", "image": "app:1", "service": SERVICE, "egress": "public"},
            400,
            "cannot have public egress",
        ),
    ],
)
async def test_a_request_for_a_service_is_refused(client, body, status, reason):
    response = await client.post("/hosts", headers=AUTH, json=body)

    assert response.status_code == status
    assert reason in str(response.json()["detail"])
    assert await _host_count() == 0


@respx.mock
async def test_a_service_with_a_secret_starts_with_the_placeholder_and_the_proxy(
    client, no_tailscale_settings, started
):
    respx.get(HEALTH).mock(return_value=httpx.Response(200))

    response = await client.post(
        "/hosts",
        headers=AUTH,
        json={
            "provider": "docker",
            "image": "app:1",
            "env": {"NOTE": "a #1", "HTTPS_PROXY": "http://mine.test:3128"},
            "service": SERVICE,
            "secrets": {"anthropic": {"value": "sk-ant-real"}},
        },
    )

    assert response.status_code == 201
    assert response.json()["status"] == "active"
    environment = started.await_args.kwargs["env"]
    assert sorted(environment) == [
        "ANTHROPIC_AUTH_TOKEN",
        "CURL_CA_BUNDLE",
        "HTTPS_PROXY",
        "NODE_EXTRA_CA_CERTS",
        "NOTE",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "SECRETS_PROXY_CA",
        "SSL_CERT_FILE",
        "https_proxy",
    ]
    assert environment["NOTE"] == "a #1"
    assert environment["HTTPS_PROXY"] == get_settings().secrets_proxy_url
    assert "sk-ant-real" not in environment.values()
    placeholder = Placeholder.read(environment["ANTHROPIC_AUTH_TOKEN"])
    async with async_session_factory() as session:
        host = (await session.scalars(select(Host))).one()
    assert (placeholder.host_id, placeholder.service) == (host.id, "anthropic")
    assert placeholder.matches(host.secrets["anthropic"]["placeholder_fingerprint"])


async def test_a_service_with_a_secret_needs_the_proxy(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "secrets_proxy_url", "")

    response = await client.post(
        "/hosts",
        headers=AUTH,
        json={
            "provider": "docker",
            "image": "app:1",
            "service": SERVICE,
            "secrets": {"anthropic": {"value": "sk-ant-real"}},
        },
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "SECRETS_PROXY_NOT_CONFIGURED"
    assert await _host_count() == 0


async def test_a_service_is_refused_on_a_provider_without_it(client, stub_provider):
    response = await client.post(
        "/hosts", headers=AUTH, json={"provider": "stub", "image": "app:1", "service": SERVICE}
    )

    assert response.status_code == 400
    assert "VM provider 'stub' does not support ServiceCapability" in response.json()["detail"]
    assert await _host_count() == 0


async def test_the_route_of_the_service_answers_404_for_a_host_with_none(client):
    now = utc_now()
    host = Host(
        id=uuid.uuid4(),
        name="sb-plain",
        service_account="service",
        status=HostStatus.ACTIVE.value,
        provider="docker",
        image="sandbox:latest",
        env={},
        created_at=now,
        updated_at=now,
    )
    async with async_session_factory() as session:
        session.add(host)
        await session.commit()

    found = await client.get(f"/hosts/{host.id}", headers=AUTH)
    response = await client.get(f"/hosts/{host.id}/service", headers=AUTH)

    assert found.status_code == 200
    assert response.status_code == 404
    assert response.json()["detail"] == "host has no service"


async def test_the_route_of_the_service_answers_404_for_no_host(client):
    response = await client.get(f"/hosts/{uuid.uuid4()}/service", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["detail"] == "host not found"


@respx.mock
async def test_the_health_path_of_an_ipv6_address_is_asked_in_brackets(
    no_tailscale_settings, started, monkeypatch
):
    started.return_value = VMCreateResult(
        provider_id="sb-1", name="sb-1", ssh_username="", http_host="fd00::10", http_port=49160
    )
    health = respx.get("http://[fd00::10]:49160/health").mock(return_value=httpx.Response(200))

    async with async_session_factory() as session:
        host = await HostService(session).create_host(
            env={}, image="app:1", provider="docker", service=SERVICE
        )

    assert health.called
    assert host.status == HostStatus.ACTIVE.value


@respx.mock
async def test_a_provider_that_fails_during_the_wait_fails_the_host(
    no_tailscale_settings, started, monkeypatch
):
    monkeypatch.setattr(
        "providers.docker.provider.DockerProvider.get_service_exit",
        AsyncMock(side_effect=ProviderTransportError("the daemon is down")),
    )
    respx.get(HEALTH).mock(side_effect=httpx.ConnectError("refused"))

    async with async_session_factory() as session:
        with pytest.raises(Exception, match="the daemon is down"):
            await HostService(session).create_host(
                env={}, image="app:1", provider="docker", service=SERVICE
            )
        host = (await session.scalars(select(Host))).one()

    assert host.status == HostStatus.ERROR.value
