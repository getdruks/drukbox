import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from core.database import async_session_factory
from core.settings import Settings, get_settings
from hosts.exceptions import HostCapacityError, ProvisioningFailedError
from hosts.models import Host, HostStatus
from hosts.pool import _MAX_CONSECUTIVE_CREATE_FAILURES, maintain_pool
from hosts.service import HostService, utc_now
from hosts.tests.conftest import create_host_record
from providers.capabilities import Egress
from providers.exceptions import ProviderTransportError
from service_accounts.models import ServiceAccount


@pytest.fixture(autouse=True)
def fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def pooled_settings(monkeypatch):
    """Force the pool to be enabled for this test, via the POOL_SIZE alias."""
    monkeypatch.setenv("POOL_SIZE", "2")
    monkeypatch.delenv("POOL_SIZES", raising=False)
    monkeypatch.setenv("POOL_HOST_MAX_AGE_HOURS", "4")
    # A high per-tick cap lets one maintain_pool() call refill a whole deficit.
    monkeypatch.setenv("POOL_MAX_CREATES_PER_TICK", "100")
    return get_settings()


@pytest.fixture
def multi_pool_settings(monkeypatch):
    """Warm targets for two providers ("exe" and the conftest "stub")."""
    monkeypatch.setenv("POOL_SIZES", '{"exe": 2, "stub": 1}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    monkeypatch.setenv("POOL_HOST_MAX_AGE_HOURS", "4")
    monkeypatch.setenv("POOL_MAX_CREATES_PER_TICK", "100")
    return get_settings()


async def _pool_counts_by_provider() -> dict[str, int]:
    async with async_session_factory() as session:
        counted = await session.execute(
            select(Host.provider, func.count())
            .where(Host.is_active)
            .where(Host.pool_member.is_(True))
            .where(Host.claimed_at.is_(None))
            .group_by(Host.provider)
        )
    return {provider: count for provider, count in counted.all()}


async def _seed_pool_host(
    *, name: str, status: str = HostStatus.ACTIVE.value, pool_member: bool = True, **columns: Any
) -> Host:
    return await create_host_record(name=name, status=status, pool_member=pool_member, **columns)


async def test_create_host_claims_pool_member_when_eligible(pooled_settings, monkeypatch):
    pool_host = await _seed_pool_host(name="lb-pool-1")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None
        )

    assert result.id == pool_host.id
    assert result.claimed_at
    mocked_provision.assert_not_awaited()


async def test_pool_never_claims_or_sheds_demand_hosts(pooled_settings, monkeypatch):
    # A demand host has claimed_at NULL like a warm member; only pool_member keeps
    # the claim, count and shed away from it.
    demand = await _seed_pool_host(
        name="lb-demand-1", pool_member=False, env={"SECRET": "caller-a"}
    )
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", AsyncMock())
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None
        )
    assert result.id != demand.id
    assert not result.claimed_at

    for index in range(3):
        await _seed_pool_host(name=f"lb-pool-{index}")

    summary = await maintain_pool()

    assert summary.removed_excess == 1
    async with async_session_factory() as session:
        assert (await session.get_one(Host, demand.id)).is_active


async def test_create_host_falls_back_to_fresh_when_pool_empty(pooled_settings, monkeypatch):
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None
        )

    assert not result.claimed_at
    assert result.status == HostStatus.PROVISIONING.value
    mocked_provision.assert_awaited_once()


@pytest.mark.parametrize(
    "customization",
    [
        {"env": {"SANDBOX_X": "value"}},
        {"image": "custom-image:tag"},
        {"instance_type": "stub-large"},
        {"disk_gb": 200},
        {"cpu": 8},
        {"memory_gb": 16},
    ],
)
async def test_create_host_skips_pool_for_a_customized_request(
    multi_pool_settings, monkeypatch, stub_provider, customization
):
    # Pool members are warmed with the provider's defaults.
    monkeypatch.setattr(stub_provider, "supports_cpu", True)
    monkeypatch.setattr(stub_provider, "supports_memory_gb", True)
    pool_host = await _seed_pool_host(name="lb-pool-stub", provider="stub")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)
    request: dict[str, Any] = {"env": {}, "image": None, **customization}

    async with async_session_factory() as session:
        service = HostService(session, settings=multi_pool_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, provider="stub", **request
        )

    assert result.id != pool_host.id
    assert not result.claimed_at
    assert {name: getattr(result, name) for name in customization} == customization
    mocked_provision.assert_awaited_once()


async def test_create_host_skips_pool_when_provider_has_no_target(
    pooled_settings, monkeypatch, stub_provider
):
    # A provider without a target claims nothing, even while a member of it is
    # still warm.
    await _seed_pool_host(name="lb-pool-stub", provider="stub")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None, provider="stub"
        )

    assert not result.claimed_at
    assert result.provider == "stub"
    mocked_provision.assert_awaited_once()


async def test_create_host_claims_pool_member_of_the_pinned_provider(
    multi_pool_settings, monkeypatch, stub_provider
):
    await _seed_pool_host(name="lb-pool-exe")
    stub_host = await _seed_pool_host(name="lb-pool-stub", provider="stub")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session, settings=multi_pool_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None, provider="stub"
        )

    assert result.id == stub_host.id
    assert result.claimed_at
    mocked_provision.assert_not_awaited()


async def test_create_host_never_claims_another_providers_pool_member(
    multi_pool_settings, monkeypatch, stub_provider
):
    # Only an exe host is warm; a stub request has a pool target but must
    # provision fresh rather than cross providers.
    exe_host = await _seed_pool_host(name="lb-pool-exe")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session, settings=multi_pool_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None, provider="stub"
        )

    assert result.id != exe_host.id
    assert result.provider == "stub"
    assert not result.claimed_at
    mocked_provision.assert_awaited_once()


async def test_create_host_refuses_a_provider_at_its_host_limit(monkeypatch, stub_provider):
    # The warm pool member counts toward exe's limit; stub has none.
    monkeypatch.setenv("HOST_LIMITS", '{"exe": 1}')
    settings = Settings()  # pyright: ignore[reportCallIssue]
    await _seed_pool_host(name="lb-pool-exe")
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        with pytest.raises(HostCapacityError):
            await HostService(session, settings=settings).create_host(
                env={}, image=None, provider="exe"
            )
    async with async_session_factory() as session:
        await HostService(session, settings=settings).create_host(
            env={}, image=None, provider="stub"
        )
        counted = await session.execute(
            select(Host.provider, func.count()).where(Host.is_active).group_by(Host.provider)
        )

    assert {provider: count for provider, count in counted.all()} == {"exe": 1, "stub": 1}


async def test_create_host_gives_the_slot_of_a_stopped_vm(monkeypatch, stub_provider):
    monkeypatch.setenv("HOST_LIMITS", '{"stub": 1}')
    settings = Settings()  # pyright: ignore[reportCallIssue]
    await _seed_pool_host(name="lb-stopped", provider="stub", pool_member=False)
    monkeypatch.setattr(stub_provider, "get_sleeping_vms", AsyncMock(return_value={"lb-stopped"}))
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        await HostService(session, settings=settings).create_host(
            env={}, image=None, provider="stub"
        )

    mocked_provision.assert_awaited_once()


async def test_a_provisioning_host_keeps_its_slot_whatever_its_vm_shows(monkeypatch, stub_provider):
    monkeypatch.setenv("HOST_LIMITS", '{"stub": 1}')
    settings = Settings()  # pyright: ignore[reportCallIssue]
    await _seed_pool_host(
        name="lb-creating",
        provider="stub",
        status=HostStatus.CREATING_VM.value,
        pool_member=False,
    )
    monkeypatch.setattr(stub_provider, "get_sleeping_vms", AsyncMock(return_value={"lb-creating"}))
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        with pytest.raises(HostCapacityError):
            await HostService(session, settings=settings).create_host(
                env={}, image=None, provider="stub"
            )


async def test_create_host_fails_when_the_provider_cannot_list_its_sleeping_vms(
    monkeypatch, stub_provider
):
    monkeypatch.setenv("HOST_LIMITS", '{"stub": 1}')
    settings = Settings()  # pyright: ignore[reportCallIssue]
    monkeypatch.setattr(
        stub_provider,
        "get_sleeping_vms",
        AsyncMock(side_effect=ProviderTransportError("sandboxd is not reachable")),
    )

    async with async_session_factory() as session:
        with pytest.raises(ProvisioningFailedError, match="sandboxd is not reachable"):
            await HostService(session, settings=settings).create_host(
                env={}, image=None, provider="stub"
            )
        counted = await session.execute(
            select(func.count()).select_from(Host).where(Host.is_active)
        )

    assert not counted.scalar_one()


async def test_a_stopped_vm_still_counts_against_its_service_account(monkeypatch, stub_provider):
    # HOST_LIMITS does not gate a wake, so this limit bounds what one caller can wake at once.
    monkeypatch.setenv("HOST_LIMITS", '{"stub": 1}')
    settings = Settings()  # pyright: ignore[reportCallIssue]
    async with async_session_factory() as session:
        session.add_all(
            [
                ServiceAccount(name="account-a", host_limits={"stub": 1}),
                ServiceAccount(name="account-b"),
            ]
        )
        await session.commit()
    await _seed_pool_host(
        name="lb-stopped", provider="stub", pool_member=False, service_account="account-a"
    )
    monkeypatch.setattr(stub_provider, "get_sleeping_vms", AsyncMock(return_value={"lb-stopped"}))
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=settings)
        with pytest.raises(HostCapacityError, match="service account"):
            await service.get_or_create_host(
                service_account="account-a", env={}, image=None, provider="stub"
            )
        await service.get_or_create_host(
            service_account="account-b", env={}, image=None, provider="stub"
        )


async def test_an_expired_or_failed_host_leaves_its_accounts_provider_slot(
    monkeypatch, stub_provider
):
    async with async_session_factory() as session:
        session.add(ServiceAccount(name="account-a", host_limits={"stub": 1}))
        await session.commit()
    await _seed_pool_host(
        name="lb-failed",
        provider="stub",
        status=HostStatus.ERROR.value,
        pool_member=False,
        service_account="account-a",
    )
    await _seed_pool_host(
        name="lb-expired",
        provider="stub",
        expires_at=utc_now() - timedelta(minutes=1),
        pool_member=False,
        service_account="account-a",
    )
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        await HostService(session).get_or_create_host(
            service_account="account-a", env={}, image=None, provider="stub"
        )

    mocked_provision.assert_awaited_once()


async def test_an_account_at_its_provider_limit_claims_no_warm_host(pooled_settings, monkeypatch):
    async with async_session_factory() as session:
        session.add(ServiceAccount(name="account-a", host_limits={"exe": 1}))
        await session.commit()
    await _seed_pool_host(name="lb-owned", pool_member=False, service_account="account-a")
    pool_host = await _seed_pool_host(name="lb-pool-1")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        with pytest.raises(HostCapacityError, match="for provider 'exe'"):
            await HostService(session, settings=pooled_settings).get_or_create_host(
                service_account="account-a", env={}, image=None
            )

    async with async_session_factory() as session:
        unclaimed = await session.get_one(Host, pool_host.id)
    assert not unclaimed.claimed_at
    assert not unclaimed.service_account
    mocked_provision.assert_not_awaited()


@pytest.fixture
def docker_pool_settings(monkeypatch):
    monkeypatch.setenv("POOL_SIZES", '{"docker": 1}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    return get_settings()


async def test_create_host_skips_pool_when_egress_is_public(docker_pool_settings, monkeypatch):
    # A pool host has no egress rules.
    pool_host = await _seed_pool_host(name="sb-pool-docker", provider="docker")
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=docker_pool_settings)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN,
            env={},
            image=None,
            provider="docker",
            egress=Egress.PUBLIC,
        )

    assert result.id != pool_host.id
    assert result.egress == "public"
    assert not result.claimed_at


async def test_pool_claim_overrides_pool_max_age_with_caller_expires_at(
    pooled_settings, monkeypatch
):
    pool_expires_at = datetime.now(UTC) + timedelta(hours=4)
    await _seed_pool_host(name="lb-pool-1", expires_at=pool_expires_at)
    caller_expires_at = datetime.now(UTC) + timedelta(hours=1)
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        claimed = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None, expires_at=caller_expires_at
        )

    assert claimed.expires_at
    assert abs((claimed.expires_at - caller_expires_at).total_seconds()) < 1


async def test_pool_claim_stamps_default_lease_when_caller_omits_expires_at(
    pooled_settings, monkeypatch
):
    # A claim without a caller expires_at carries the default lease, replacing
    # the warm-pool max-age TTL — so a claimed host never leaks forever and
    # its owner can keep it alive through renewal.
    pool_expires_at = datetime.now(UTC) + timedelta(hours=4)
    await _seed_pool_host(name="lb-pool-1", expires_at=pool_expires_at)
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        claimed = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None
        )

    lease_end = utc_now() + timedelta(seconds=pooled_settings.lease_default_ttl)
    assert claimed.expires_at
    assert abs((claimed.expires_at - lease_end).total_seconds()) < 5


async def test_pool_claim_honors_explicit_permanent_lease(pooled_settings, monkeypatch):
    await _seed_pool_host(name="lb-pool-1", expires_at=datetime.now(UTC) + timedelta(hours=4))
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        claimed = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None, permanent=True
        )

    assert not claimed.expires_at


async def test_concurrent_claims_dont_grab_the_same_pool_host(pooled_settings, monkeypatch):
    pool_host = await _seed_pool_host(name="lb-pool-only")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async def attempt_claim():
        async with async_session_factory() as session:
            service = HostService(session, settings=pooled_settings)
            return await service.get_or_create_host(
                service_account=ServiceAccount.ADMIN, env={}, image=None
            )

    first, second = await asyncio.gather(attempt_claim(), attempt_claim())

    claim_ids = {host.id for host in (first, second) if host.claimed_at}
    fresh_ids = {host.id for host in (first, second) if not host.claimed_at}
    assert claim_ids == {pool_host.id}
    assert len(fresh_ids) == 1
    mocked_provision.assert_awaited_once()


async def test_maintain_pool_tops_up_only_the_deficit(pooled_settings, monkeypatch):
    await _seed_pool_host(name="lb-pool-existing")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    summary = await maintain_pool()

    assert summary.created == pooled_settings.pool_size - 1


async def test_maintain_pool_tops_up_each_provider_toward_its_target(
    multi_pool_settings, monkeypatch, stub_provider
):
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    summary = await maintain_pool()

    assert summary.created == 3
    assert await _pool_counts_by_provider() == {"exe": 2, "stub": 1}


async def test_maintain_pool_sheds_excess_per_provider(monkeypatch, stub_provider):
    # exe is over target while stub is exactly on target; only exe sheds, and
    # only down to its own target.
    monkeypatch.setenv("POOL_SIZES", '{"exe": 1, "stub": 2}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", AsyncMock())
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", AsyncMock())
    for i in range(3):
        await _seed_pool_host(name=f"lb-exe-{i}")
    for i in range(2):
        await _seed_pool_host(name=f"lb-stub-{i}", provider="stub")

    summary = await maintain_pool()

    assert summary.removed_excess == 2
    assert summary.created == 0
    assert await _pool_counts_by_provider() == {"exe": 1, "stub": 2}


async def test_maintain_pool_sheds_provider_dropped_from_targets(monkeypatch, stub_provider):
    # stub carries no target at all: its warm hosts shed to zero instead of
    # idling until the max-age TTL, while exe tops up toward its own target.
    monkeypatch.setenv("POOL_SIZES", '{"exe": 1}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())
    monkeypatch.setattr("networking.tailscale.Tailscale.release_device", AsyncMock())
    stub_host = await _seed_pool_host(name="lb-stub-0", provider="stub")

    summary = await maintain_pool()

    assert summary.removed_excess == 1
    assert summary.created == 1
    assert stub_provider.deleted == [stub_host.name]
    assert await _pool_counts_by_provider() == {"exe": 1}


async def test_maintain_pool_caps_total_creates_across_providers(monkeypatch, stub_provider):
    monkeypatch.setenv("POOL_SIZES", '{"exe": 5, "stub": 5}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    monkeypatch.setenv("POOL_MAX_CREATES_PER_TICK", "3")
    provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", provision)

    summary = await maintain_pool()

    assert summary.created == 3
    assert provision.await_count == 3
    # The budget round-robins across providers instead of filling one
    # first: two providers under a cap of 3 split 2/1, in an order that
    # is shuffled per tick.
    counts = await _pool_counts_by_provider()
    assert set(counts) == {"exe", "stub"}
    assert sorted(counts.values()) == [1, 2]


async def test_maintain_pool_reaches_other_providers_when_one_keeps_failing(
    monkeypatch, stub_provider
):
    # With a per-tick cap of 1 and exe's creates permanently failing, a fixed
    # top-up order would retry exe every tick and never warm stub. The
    # per-tick shuffle must reach stub across ticks (the odds of 50 shuffles
    # all leading with exe are 2**-50).
    monkeypatch.setenv("POOL_SIZES", '{"exe": 2, "stub": 1}')
    monkeypatch.delenv("POOL_SIZE", raising=False)
    monkeypatch.setenv("POOL_MAX_CREATES_PER_TICK", "1")
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())
    real_create_host = HostService.create_host

    async def create_host_with_exe_down(self, **kwargs):
        if kwargs.get("provider") == "exe":
            raise RuntimeError("exe provider down")
        return await real_create_host(self, **kwargs)

    monkeypatch.setattr("hosts.service.HostService.create_host", create_host_with_exe_down)

    for _ in range(50):
        await maintain_pool()
        if await _pool_counts_by_provider() == {"stub": 1}:
            break
    assert await _pool_counts_by_provider() == {"stub": 1}


async def test_maintain_pool_excludes_expired_hosts_from_count(pooled_settings, monkeypatch):
    # An unclaimed host past its expires_at is left to the janitor and does not
    # count toward the target.
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())
    await _seed_pool_host(
        name="lb-pool-expiring",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    summary = await maintain_pool()

    assert summary.created == pooled_settings.pool_size


async def test_maintain_pool_breaks_after_consecutive_create_failures(pooled_settings, monkeypatch):
    # When provisioning keeps failing (e.g. provider outage), the maintainer
    # should bail out after the limit instead of looping pool_size times.
    provision = AsyncMock(side_effect=RuntimeError("provider down"))
    monkeypatch.setattr("hosts.service.HostService.provision", provision)

    monkeypatch.setenv("POOL_SIZE", "10")
    get_settings.cache_clear()
    summary = await maintain_pool()
    assert summary.created == 0
    # The breaker must trip at the failure limit, not grind through all 10
    # pool slots — created==0 alone can't tell those apart.
    assert provision.await_count == _MAX_CONSECUTIVE_CREATE_FAILURES


async def test_create_host_ignores_pool_when_pool_size_is_zero(monkeypatch):
    await _seed_pool_host(name="ch-orphan-pool-host")
    mocked_provision = AsyncMock()
    monkeypatch.setattr("hosts.service.HostService.provision", mocked_provision)

    async with async_session_factory() as session:
        service = HostService(session)
        result = await service.get_or_create_host(
            service_account=ServiceAccount.ADMIN, env={}, image=None
        )

    assert not result.claimed_at
    mocked_provision.assert_awaited_once()


async def test_pool_shed_skips_a_host_claimed_in_the_race(pooled_settings, monkeypatch):
    # A pool host claimed between the maintainer's excess selection and the
    # shed's locked delete must be left for its owner, not torn down.
    delete_vm = AsyncMock()
    monkeypatch.setattr("providers.exe.provider.ExeProvider.delete_vm", delete_vm)
    claimed = await _seed_pool_host(name="lb-claimed", claimed_at=utc_now())

    async with async_session_factory() as session:
        service = HostService(session, settings=pooled_settings)
        deleted = await service.delete_host(
            claimed.id, service_account=ServiceAccount.ADMIN, pool_shed=True
        )

    assert not deleted
    delete_vm.assert_not_awaited()
    async with async_session_factory() as session:
        assert (await session.get_one(Host, claimed.id)).is_active
