import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import func, select
from uuid6 import uuid7

from core.database import async_session_factory
from core.settings import get_settings
from hosts.models import Host, HostStatus
from hosts.service import utc_now
from providers.exe.settings import ExeSettings
from templates.models import Template, TemplateStatus
from templates.tests.conftest import create_template_record

AUTH_HEADERS = {"Authorization": "Bearer service-token"}


async def test_create_host_resolves_template_id(client, monkeypatch):
    template = await create_template_record(image="derived:image-by-id")
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    before = utc_now()
    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": str(template.id)},
    )
    after = utc_now()

    assert response.status_code == 201
    assert response.json()["image"] == "derived:image-by-id"
    async with async_session_factory() as session:
        host = await session.get(Host, uuid.UUID(response.json()["id"]))
        used_template = await session.get(Template, template.id)
    assert host
    assert host.image == "derived:image-by-id"
    assert used_template
    assert used_template.last_used_at
    assert before <= used_template.last_used_at <= after


async def test_create_host_sizes_a_host_forked_from_a_template(client, monkeypatch):
    template = await create_template_record(image="derived:sized")
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": str(template.id), "cpu": 8, "memory_gb": 16},
    )

    assert response.status_code == 201
    async with async_session_factory() as session:
        host = await session.get(Host, uuid.UUID(response.json()["id"]))
    assert host
    assert (host.image, host.cpu, host.memory_gb) == ("derived:sized", 8, 16)


async def test_create_host_rejects_building_template(client):
    template = await create_template_record(status=TemplateStatus.BUILDING.value)

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": str(template.id)},
    )

    assert response.status_code == 409
    assert str(template.id) in response.json()["detail"]
    assert TemplateStatus.BUILDING.value in response.json()["detail"]
    assert response.json()["error_code"] == "TEMPLATE_NOT_AVAILABLE"
    async with async_session_factory() as session:
        host_count = await session.scalar(select(func.count()).select_from(Host))
    assert host_count == 0


async def test_create_host_rejects_failed_template_with_last_error(client):
    template = await create_template_record(
        status=TemplateStatus.FAILED.value,
        last_error="ProviderTransportError: builder unavailable",
    )

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": str(template.id)},
    )

    assert response.status_code == 409
    assert str(template.id) in response.json()["detail"]
    assert TemplateStatus.FAILED.value in response.json()["detail"]
    assert "ProviderTransportError: builder unavailable" in response.json()["detail"]


async def test_create_host_rejects_unknown_template_id(client):
    """An unknown template ID is bad host-create input, not a route 404."""
    missing_id = str(uuid7())

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": missing_id},
    )

    assert response.status_code == 400
    assert missing_id in response.json()["detail"]
    assert "not found" in response.json()["detail"]
    assert response.json()["error_code"] == "UNKNOWN_TEMPLATE"


async def test_create_host_rejects_an_image_with_a_template(client):
    template = await create_template_record(image="derived:image")

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"image": "explicit:image", "template": str(template.id)},
    )

    assert response.status_code == 422
    assert "an image or a template" in response.text


async def test_create_host_template_request_bypasses_pool(client, monkeypatch):
    """A template request provisions fresh instead of claiming a default-image pool host."""
    monkeypatch.setenv("POOL_SIZE", "1")
    monkeypatch.delenv("POOL_SIZES", raising=False)
    get_settings.cache_clear()
    now = utc_now()
    pool_host = Host(
        id=uuid7(),
        name="sb-template-pool",
        status=HostStatus.ACTIVE.value,
        provider="exe",
        image=ExeSettings().default_image,  # pyright: ignore[reportCallIssue]
        env={},
        internal_ssh_host="sb-template-pool.example.ts.net",
        external_ssh_host="",
        external_ssh_port=22,
        known_hosts="",
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(hours=4),
        pool_member=True,
        last_error="",
    )
    template = await create_template_record(image="derived:fresh")
    async with async_session_factory() as session:
        session.add(pool_host)
        await session.commit()
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    try:
        response = await client.post(
            "/hosts",
            headers=AUTH_HEADERS,
            json={"template": str(template.id)},
        )
    finally:
        get_settings.cache_clear()

    assert response.status_code == 201
    assert response.json()["id"] != str(pool_host.id)
    assert response.json()["image"] == "derived:fresh"
    mocked_provision.assert_awaited_once()


async def test_create_host_cannot_resolve_another_providers_template(client):
    template = await create_template_record(
        provider="other-provider",
        image="derived:other-provider",
    )

    response = await client.post(
        "/hosts",
        headers=AUTH_HEADERS,
        json={"template": str(template.id)},
    )

    assert response.status_code == 400
    assert str(template.id) in response.json()["detail"]
    assert "provider 'exe'" in response.json()["detail"]
