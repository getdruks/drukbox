import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.database import async_session_factory, engine
from core.exceptions import ResourceNotFoundError
from core.settings import get_settings
from hosts.janitor import purge_deleted_hosts, reap_expired_hosts
from hosts.models import Host, HostStatus
from hosts.service import HostService
from hosts.tests.conftest import StubVMProvider, create_host_record
from service_accounts.models import ServiceAccount


async def test_janitor_deletes_host_past_expires_at(monkeypatch):
    release = AsyncMock()
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", release)
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", AsyncMock())
    host = await create_host_record(
        name="lb-sandbox-expired",
        status=HostStatus.ACTIVE.value,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        tailscale_device_id="n123CNTRL",
    )

    reaped = await reap_expired_hosts()

    assert reaped == [host.id]
    release.assert_awaited_once_with("n123CNTRL")

    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).deleted_at


async def test_janitor_removes_the_secrets_of_an_expired_host(
    stub_provider: StubVMProvider,
) -> None:
    stub_provider.secrets = MagicMock(delete_secrets=AsyncMock())
    host = await create_host_record(
        name="sb-expired",
        status=HostStatus.ACTIVE.value,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        provider="stub",
    )

    assert await reap_expired_hosts() == [host.id]

    stub_provider.secrets.delete_secrets.assert_awaited_once_with(vm="sb-expired")
    assert stub_provider.deleted == ["sb-expired"]


async def test_janitor_leaves_unexpired_hosts_alone(monkeypatch):
    mocked_delete_device = AsyncMock()
    mocked_delete_vm = AsyncMock()
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", mocked_delete_device)
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", mocked_delete_vm)
    host = await create_host_record(
        name="lb-sandbox-fresh",
        status=HostStatus.ACTIVE.value,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        tailscale_device_id="n123CNTRL",
    )

    reaped = await reap_expired_hosts()

    assert reaped == []
    mocked_delete_device.assert_not_awaited()
    mocked_delete_vm.assert_not_awaited()

    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).is_active


async def test_janitor_ignores_hosts_without_expires_at(monkeypatch):
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", AsyncMock())
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", AsyncMock())
    host = await create_host_record(
        name="lb-sandbox-no-ttl",
        status=HostStatus.ACTIVE.value,
        expires_at=None,
        tailscale_device_id="n123CNTRL",
    )

    reaped = await reap_expired_hosts()

    assert reaped == []

    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).is_active


async def test_janitor_delete_skips_a_host_renewed_in_the_race(monkeypatch):
    # A host renewed between the janitor's expired-id selection and the locked
    # per-row delete must be spared — a 200 renewal is a keepalive promise.
    delete_vm = AsyncMock()
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", delete_vm)
    host = await create_host_record(
        name="lb-sandbox-raced",
        status=HostStatus.ACTIVE.value,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    # The janitor already selected this id as expired; the owner's renewal
    # commits before the janitor's delete acquires the row lock.
    async with async_session_factory() as session:
        await HostService(session).renew_host(host.id, service_account=ServiceAccount.ADMIN)

    async with async_session_factory() as session:
        deleted = await HostService(session).delete_host(
            host.id, service_account=ServiceAccount.ADMIN, force=True, expired_only=True
        )

    assert not deleted
    delete_vm.assert_not_awaited()
    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).is_active


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="SQLite has no row locks")
@pytest.mark.parametrize("use", ["renew", "claim", "delete"])
async def test_a_host_under_deletion_is_gone_for_every_other_caller(monkeypatch, use):
    host = await create_host_record(
        name="lb-sandbox-going",
        status=HostStatus.ACTIVE.value,
        pool_member=use == "claim",
        tailscale_device_id="n123CNTRL",
    )
    admin = ServiceAccount.ADMIN

    async def use_host() -> Host | bool | None:
        async with async_session_factory() as session:
            service = HostService(session)
            if use == "renew":
                return await service.renew_host(host.id, service_account=admin)
            if use == "delete":
                return await service.delete_host(host.id, service_account=admin)
            return await service._try_claim_pool_host(service_account=admin, provider=host.provider)

    uses: list[asyncio.Task[Host | bool | None]] = []

    async def delete_vm(self, name: str) -> None:
        if not uses:
            uses.append(asyncio.create_task(use_host()))
            await asyncio.wait(uses, timeout=0.5)

    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", delete_vm)
    async with async_session_factory() as session:
        await HostService(session, tailscale=AsyncMock()).delete_host(
            host.id, service_account=admin
        )

    if use == "claim":
        assert not await uses[0]
    else:
        with pytest.raises(ResourceNotFoundError):
            await uses[0]


async def test_reap_does_not_report_a_host_renewed_in_the_race(monkeypatch):
    # End-to-end reporting under the renewal race: the janitor selected the id
    # as expired, the owner's renewal lands before the locked delete — the
    # host survives and must not be logged or returned as reaped.
    delete_vm = AsyncMock()
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", delete_vm)

    real_delete_host = HostService.delete_host

    async def renew_then_delete(self, host_id, **kwargs):
        async with async_session_factory() as session:
            await HostService(session).renew_host(host_id, service_account=ServiceAccount.ADMIN)
        return await real_delete_host(self, host_id, **kwargs)

    monkeypatch.setattr("hosts.service.HostService.delete_host", renew_then_delete)
    host = await create_host_record(
        name="lb-sandbox-race-report",
        status=HostStatus.ACTIVE.value,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    reaped = await reap_expired_hosts()

    assert reaped == []
    delete_vm.assert_not_awaited()
    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).is_active


async def test_janitor_force_reaps_abandoned_early_state_host(monkeypatch):
    # An expired safety TTL on an early-state row means provisioning was
    # abandoned (a live provision's TTL is still in the future). The janitor
    # force-reaps it and tears down any VM partial provisioning may have created.
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", AsyncMock())
    delete_vm = AsyncMock()
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", delete_vm)
    host = await create_host_record(
        name="lb-sandbox-stuck",
        status=HostStatus.CREATING_VM.value,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    reaped = await reap_expired_hosts()

    assert reaped == [host.id]
    delete_vm.assert_awaited_once_with("lb-sandbox-stuck")
    async with async_session_factory() as session:
        assert (await session.get_one(Host, host.id)).deleted_at


async def test_janitor_purges_a_host_deleted_before_the_retention_and_keeps_a_later_one():
    old = await create_host_record(
        name="lb-sandbox-old", status=HostStatus.ACTIVE.value, expires_at=None
    )
    recent = await create_host_record(
        name="lb-sandbox-recent", status=HostStatus.ACTIVE.value, expires_at=None
    )
    live = await create_host_record(
        name="lb-sandbox-live", status=HostStatus.ACTIVE.value, expires_at=None
    )
    retention = timedelta(days=get_settings().host_deleted_retention_days)
    async with async_session_factory() as session:
        (await session.get_one(Host, old.id)).deleted_at = datetime.now(UTC) - retention
        (await session.get_one(Host, recent.id)).deleted_at = datetime.now(UTC)
        await session.commit()

    assert await purge_deleted_hosts() == 1

    async with async_session_factory() as session:
        assert not await session.get(Host, old.id)
        assert await session.get(Host, recent.id)
        assert await session.get(Host, live.id)
