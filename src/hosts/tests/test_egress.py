"""Hosts that reach public addresses only."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from core.database import async_session_factory
from hosts.models import Host
from hosts.service import HostService
from providers.base import VMCreateResult
from providers.capabilities import Egress


async def _host_count() -> int:
    async with async_session_factory() as session:
        return await session.scalar(select(func.count()).select_from(Host)) or 0


@pytest.mark.usefixtures("public_egress_network")
async def test_create_host_records_public_egress_and_returns_it(client, monkeypatch):
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    response = await client.post(
        "/hosts",
        headers={"Authorization": "Bearer service-token"},
        json={"provider": "docker", "egress": "public"},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["egress"] == "public"
    async with async_session_factory() as session:
        host = await session.get(Host, uuid.UUID(payload["id"]))
        assert host
        assert host.egress == "public"


async def test_create_host_refuses_public_egress_on_a_provider_without_it(client, stub_provider):
    response = await client.post(
        "/hosts",
        headers={"Authorization": "Bearer service-token"},
        json={"provider": "stub", "egress": "public"},
    )

    assert response.status_code == 400
    assert "VM provider 'stub' does not support PublicEgressCapability" in response.json()["detail"]
    assert await _host_count() == 0


async def test_create_host_refuses_public_egress_without_a_public_network(
    client, monkeypatch, docker_provider
):
    monkeypatch.setattr(docker_provider.settings, "public_egress_network", None)

    response = await client.post(
        "/hosts",
        headers={"Authorization": "Bearer service-token"},
        json={"provider": "docker", "egress": "public"},
    )

    assert response.status_code == 400
    assert "DOCKER_PUBLIC_EGRESS_NETWORK" in response.json()["detail"]
    assert await _host_count() == 0


@pytest.mark.usefixtures("public_egress_network")
async def test_create_host_refuses_secrets_with_public_egress(client):
    response = await client.post(
        "/hosts",
        headers={"Authorization": "Bearer service-token"},
        json={
            "provider": "docker",
            "egress": "public",
            "secrets": {"anthropic": {"value": "sk-ant-real"}},
        },
    )

    assert response.status_code == 400
    assert "cannot hold secrets" in response.json()["detail"]
    assert await _host_count() == 0


async def test_create_host_rejects_an_unknown_egress(client):
    response = await client.post(
        "/hosts",
        headers={"Authorization": "Bearer service-token"},
        json={"provider": "docker", "egress": "private"},
    )

    assert response.status_code == 422


@pytest.mark.usefixtures("public_egress_network")
async def test_provision_hands_the_egress_of_the_row_to_the_provider(
    no_tailscale_settings, monkeypatch
):
    create_vm = AsyncMock(
        return_value=VMCreateResult(
            provider_id="sb-1", name="sb-1", ssh_port=49160, ssh_username="root"
        )
    )
    monkeypatch.setattr("providers.docker.provider.DockerProvider.create_vm", create_vm)
    monkeypatch.setattr("hosts.service.HostService.scan_known_hosts", AsyncMock(return_value=b""))

    async with async_session_factory() as session:
        await HostService(session).create_host(
            env={}, image=None, provider="docker", egress=Egress.PUBLIC
        )

    assert create_vm.await_args
    assert create_vm.await_args.kwargs["egress"] == Egress.PUBLIC
