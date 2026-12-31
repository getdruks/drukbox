from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from uuid6 import uuid7

from core.database import async_session_factory
from core.settings import get_settings
from hosts.models import Host, HostStatus
from hosts.service import HostService, utc_now

ADMIN = {"Authorization": "Bearer service-token"}


@pytest.fixture(autouse=True)
def provision(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    provision = AsyncMock()
    monkeypatch.setattr(HostService, "provision", provision)
    return provision


async def issue(client: AsyncClient, name: str) -> dict[str, str]:
    response = await client.post("/service-accounts", json={"name": name}, headers=ADMIN)
    return {"Authorization": f"Bearer {response.json()['token']}"}


async def insert_host(service_account: str | None) -> str:
    host_id = uuid7()
    now = utc_now()
    async with async_session_factory() as session:
        session.add(
            Host(
                id=host_id,
                name=Host.build_name(host_id),
                service_account=service_account,
                image="test:image",
                status=HostStatus.ACTIVE.value,
                secrets={"github": {"issuer": {"url": "https://issuer.test/github"}}},
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    return str(host_id)


async def test_host_records_its_service_account(client: AsyncClient) -> None:
    account = await issue(client, "account-a")
    created = await client.post("/hosts", json={"service_account": "forged"}, headers=account)
    assert created.status_code == 201
    assert created.json()["service_account"] == "account-a"
    account_host = created.json()["id"]

    created = await client.post("/hosts", headers=ADMIN)
    assert created.json()["service_account"] == "admin"
    admin_host = created.json()["id"]

    listed = await client.get("/hosts", headers=ADMIN)
    assert {host["id"]: host["service_account"] for host in listed.json()} == {
        account_host: "account-a",
        admin_host: "admin",
    }


async def test_a_removed_service_account_leaves_its_hosts_to_admin(client: AsyncClient) -> None:
    account = await issue(client, "account-a")
    key = {"Idempotency-Key": "nightly-build"}
    created = await client.post("/hosts", headers={**account, **key})
    assert (await client.delete("/service-accounts/account-a", headers=ADMIN)).status_code == 204

    kept = await client.get(f"/hosts/{created.json()['id']}", headers=ADMIN)
    assert kept.json()["service_account"] == "admin"

    namesake = await issue(client, "account-a")
    assert (await client.get("/hosts", headers=namesake)).json() == []
    assert (await client.get(f"/hosts/{kept.json()['id']}", headers=namesake)).status_code == 404
    replay = await client.post("/hosts", headers={**namesake, **key})
    assert replay.status_code == 201
    assert replay.json()["id"] != kept.json()["id"]


@pytest.mark.parametrize("name", ["admin", "account-a"])
async def test_pool_claim_records_service_account_and_release_clears_it(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, name: str, provision: AsyncMock
) -> None:
    monkeypatch.setattr(get_settings(), "pool_size", 1)

    async with async_session_factory() as session:
        service = HostService(session)
        pool_host = await service.create_host(env={}, image=None, pool_member=True)
        assert not pool_host.service_account
        pool_host.status = HostStatus.ACTIVE.value
        await session.commit()
        pool_id = pool_host.id

    headers = ADMIN if name == "admin" else await issue(client, name)
    claimed = await client.post("/hosts", headers=headers)
    assert claimed.status_code == 201
    assert claimed.json()["id"] == str(pool_id)
    assert claimed.json()["service_account"] == name
    provision.assert_awaited_once()

    async with async_session_factory() as session:
        await HostService(session)._release_idempotency_loser(pool_host)

    released = await client.get(f"/hosts/{pool_id}", headers=ADMIN)
    assert not released.json()["service_account"]


async def test_a_service_account_lists_only_its_own_hosts(client: AsyncClient) -> None:
    account_a = await issue(client, "account-a")
    account_b = await issue(client, "account-b")
    host_of_a = await insert_host("account-a")
    host_of_b = await insert_host("account-b")
    unclaimed = await insert_host(None)

    async def listed(headers: dict[str, str]) -> set[str]:
        return {host["id"] for host in (await client.get("/hosts", headers=headers)).json()}

    assert await listed(account_a) == {host_of_a}
    assert await listed(account_b) == {host_of_b}
    assert await listed(ADMIN) == {host_of_a, host_of_b, unclaimed}


@pytest.mark.parametrize(
    "method, path, expected",
    [
        ("GET", "/hosts/{}", 200),
        ("POST", "/hosts/{}/renew", 200),
        ("POST", "/hosts/{}/secrets/github/refresh", 204),
        ("POST", "/http-proxies/gmail-mcp/hosts/{}", 200),
        ("DELETE", "/http-proxies/gmail-mcp/hosts/{}", 204),
        ("DELETE", "/hosts/{}", 204),
    ],
)
async def test_another_service_accounts_host_answers_as_a_missing_one(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, method: str, path: str, expected: int
) -> None:
    outside_call = AsyncMock()
    for target in (
        "secrets_exchange.client.SecretsExchange.refresh",
        "providers.exe.provider.ExeProvider.attach_http_proxy",
        "providers.exe.provider.ExeProvider.detach_http_proxy",
        "providers.exe.provider.ExeProvider.delete_vm",
    ):
        monkeypatch.setattr(target, outside_call)
    account_a = await issue(client, "account-a")
    account_b = await issue(client, "account-b")
    host_of_a = await insert_host("account-a")
    host_of_b = await insert_host("account-b")

    refused = await client.request(method, path.format(host_of_a), headers=account_b)
    missing = await client.request(method, path.format(uuid7()), headers=account_b)

    assert refused.status_code == 404
    assert refused.json() == missing.json()
    outside_call.assert_not_awaited()
    owner = await client.request(method, path.format(host_of_a), headers=account_a)
    assert owner.status_code == expected
    admin = await client.request(method, path.format(host_of_b), headers=ADMIN)
    assert admin.status_code == expected


async def test_a_service_account_at_its_provider_limit_waits_until_the_limit_rises(
    client: AsyncClient,
) -> None:
    created = await client.post(
        "/service-accounts", json={"name": "account-a", "host_limits": {"docker": 1}}, headers=ADMIN
    )
    assert created.json()["host_limits"] == {"docker": 1}
    account_a = {"Authorization": f"Bearer {created.json()['token']}"}
    account_b = await issue(client, "account-b")
    docker = {"provider": "docker"}
    # A host on another provider takes no slot of the limit for docker.
    exe = await client.post("/hosts", json={"provider": "exe"}, headers=account_a)
    assert exe.status_code == 201
    assert (await client.post("/hosts", json=docker, headers=account_a)).status_code == 201

    refused = await client.post("/hosts", json=docker, headers=account_a)

    assert refused.status_code == 503
    assert refused.json()["error_code"] == "CAPACITY"
    assert refused.headers["Retry-After"] == "30"
    assert (await client.post("/hosts", json=docker, headers=account_b)).status_code == 201
    assert (await client.post("/hosts", json=docker, headers=ADMIN)).status_code == 201
    raised = await client.patch(
        "/service-accounts/account-a", json={"host_limits": {"docker": 2}}, headers=ADMIN
    )
    assert raised.json() == {"name": "account-a", "host_limits": {"docker": 2}}
    assert (await client.post("/hosts", json=docker, headers=account_a)).status_code == 201


async def test_a_zero_provider_limit_creates_no_host_on_that_provider(
    client: AsyncClient,
) -> None:
    created = await client.post(
        "/service-accounts", json={"name": "account-a", "host_limits": {"docker": 0}}, headers=ADMIN
    )
    account = {"Authorization": f"Bearer {created.json()['token']}"}

    refused = await client.post("/hosts", json={"provider": "docker"}, headers=account)

    assert refused.status_code == 503
    assert refused.json()["error_code"] == "CAPACITY"
    assert (await client.get("/hosts", headers=ADMIN)).json() == []
    unnamed = await client.post("/hosts", json={"provider": "exe"}, headers=account)
    assert unnamed.status_code == 201


async def test_a_zero_provider_limit_refuses_a_renewal_until_the_limit_rises(
    client: AsyncClient,
) -> None:
    account = await issue(client, "account-a")
    hosts = [await insert_host("account-a"), await insert_host("account-a")]
    lease = (await client.post(f"/hosts/{hosts[0]}/renew", headers=account)).json()["expires_at"]
    await client.patch(
        "/service-accounts/account-a", json={"host_limits": {"exe": 0}}, headers=ADMIN
    )

    refused = await client.post(f"/hosts/{hosts[0]}/renew", headers=account)

    assert refused.status_code == 503
    assert refused.json()["error_code"] == "CAPACITY"
    kept = await client.get(f"/hosts/{hosts[0]}", headers=account)
    assert kept.json()["expires_at"] == lease
    # A limit below the number of live hosts still renews each of them.
    await client.patch(
        "/service-accounts/account-a", json={"host_limits": {"exe": 1}}, headers=ADMIN
    )
    for host in hosts:
        assert (await client.post(f"/hosts/{host}/renew", headers=account)).status_code == 200


async def test_a_zero_limit_of_another_provider_refuses_no_renewal(client: AsyncClient) -> None:
    account = await issue(client, "account-a")
    host = await insert_host("account-a")
    await client.patch(
        "/service-accounts/account-a", json={"host_limits": {"docker": 0}}, headers=ADMIN
    )

    assert (await client.post(f"/hosts/{host}/renew", headers=account)).status_code == 200


async def test_each_service_account_has_its_own_idempotency_keys(client: AsyncClient) -> None:
    account_a = await issue(client, "account-a")
    account_b = await issue(client, "account-b")
    key = {"Idempotency-Key": "shared-retry"}
    host_of_a = await client.post("/hosts", headers={**account_a, **key})

    host_of_b = await client.post("/hosts", headers={**account_b, **key})
    host_of_admin = await client.post("/hosts", headers={**ADMIN, **key})

    assert [host_of_b.status_code, host_of_admin.status_code] == [201, 201]
    hosts = {host_of_a.json()["id"], host_of_b.json()["id"], host_of_admin.json()["id"]}
    assert len(hosts) == 3
    for headers, host in ((account_a, host_of_a), (account_b, host_of_b), (ADMIN, host_of_admin)):
        retry = await client.post("/hosts", headers={**headers, **key})
        assert retry.json()["id"] == host.json()["id"]
