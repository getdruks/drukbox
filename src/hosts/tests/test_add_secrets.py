"""Secrets for a running host, and the host that starts ready for them."""

import uuid
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from core.database import async_session_factory
from core.settings import Settings, get_settings
from host_secrets.placeholder import Placeholder
from hosts.models import Host, HostStatus
from hosts.service import utc_now
from hosts.tests.conftest import StubVMProvider
from hosts.tests.test_host_service_account import issue
from hosts.tests.test_secrets import RecordingInjection

AUTH = {"Authorization": "Bearer service-token"}
MAIL = {
    "host": "mail.acme.test",
    "auth_variable": "MAIL_TOKEN",
    "issuer": {"url": "https://issuer.test/mail", "headers": {"X-Key": "k"}, "refresh": "45m"},
}
PROXY_VARIABLES = [
    "CURL_CA_BUNDLE",
    "HTTPS_PROXY",
    "NODE_EXTRA_CA_CERTS",
    "NO_PROXY",
    "REQUESTS_CA_BUNDLE",
    "SECRETS_PROXY_CA",
    "SSL_CERT_FILE",
    "https_proxy",
]


async def _create_host(
    *,
    accepts_secrets: bool = True,
    status: HostStatus = HostStatus.ACTIVE,
    secrets: dict[str, dict[str, object]] | None = None,
    service_account: str | None = None,
) -> uuid.UUID:
    host_id = uuid.uuid4()
    async with async_session_factory() as session:
        session.add(
            Host(
                id=host_id,
                name=f"sb-{host_id.hex[:12]}",
                image="test:image",
                status=status.value,
                secrets=secrets or {},
                accepts_secrets=accepts_secrets,
                service_account=service_account,
                created_at=utc_now(),
                updated_at=utc_now(),
            )
        )
        await session.commit()
    return host_id


async def _stored_secrets(host_id: uuid.UUID) -> dict[str, dict[str, object]]:
    async with async_session_factory() as session:
        host = await session.get(Host, host_id)
        assert host
        return dict(host.secrets)


async def test_a_running_host_gets_secrets(client: AsyncClient) -> None:
    host_id = await _create_host(secrets={"anthropic": {"value": "sk-ant-real"}})
    notes = {"host": "notes.acme.test", "auth_variable": "NOTES_TOKEN", "value": "notes-real"}

    response = await client.post(
        f"/hosts/{host_id}/secrets", headers=AUTH, json={"secrets": {"mail": MAIL, "notes": notes}}
    )

    assert response.status_code == 201
    assert sorted(response.json()) == ["mail", "notes"]
    placeholder = Placeholder.read(response.json()["mail"])
    assert (placeholder.host_id, placeholder.service) == (host_id, "mail")
    stored = await _stored_secrets(host_id)
    assert stored["anthropic"] == {"value": "sk-ant-real"}
    assert stored["notes"]["placeholder_fingerprint"] == (
        Placeholder.read(response.json()["notes"]).fingerprint
    )
    assert stored["mail"] == {
        **MAIL,
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "placeholder_fingerprint": placeholder.fingerprint,
    }


@pytest.mark.parametrize(
    ("host", "body", "status", "error_code"),
    [
        (None, {"secrets": {"mail": MAIL}}, 404, "NOT_FOUND"),
        ({"accepts_secrets": False}, {"secrets": {"mail": MAIL}}, 409, "SECRETS_NOT_ACCEPTED"),
        (
            {"status": HostStatus.BOOTSTRAPPING},
            {"secrets": {"mail": MAIL}},
            409,
            "HOST_STATE",
        ),
        (
            {"secrets": {"mail": {"value": "old"}}},
            {"secrets": {"mail": MAIL, "anthropic": {"value": "sk-ant-real"}}},
            409,
            "SECRET_EXISTS",
        ),
    ],
)
async def test_a_secret_for_a_running_host_is_refused(
    client: AsyncClient,
    host: dict[str, object] | None,
    body: dict[str, object],
    status: int,
    error_code: str,
) -> None:
    host_id = await _create_host(**host) if host else uuid.uuid4()  # pyright: ignore[reportArgumentType]

    response = await client.post(f"/hosts/{host_id}/secrets", headers=AUTH, json=body)

    assert response.status_code == status
    assert response.json()["error_code"] == error_code
    if host:
        assert await _stored_secrets(host_id) == host.get("secrets", {})


@pytest.mark.parametrize(
    "secrets",
    [
        {},
        {"Mail": MAIL},
        {"unknown": {"value": "x"}},
        {"mail": {"host": "mail.acme.test", "value": "x"}},
    ],
)
async def test_a_wrong_secret_for_a_running_host_is_refused(
    client: AsyncClient, secrets: dict[str, object]
) -> None:
    host_id = await _create_host()

    response = await client.post(
        f"/hosts/{host_id}/secrets", headers=AUTH, json={"secrets": secrets}
    )

    assert response.status_code == 422
    assert await _stored_secrets(host_id) == {}


async def test_a_host_that_accepts_secrets_starts_with_the_proxy_and_then_gets_a_secret(
    client: AsyncClient, create_vm: AsyncMock
) -> None:
    response = await client.post(
        "/hosts", headers=AUTH, json={"provider": "stub", "accepts_secrets": True}
    )

    assert response.status_code == 201
    assert "accepts_secrets" not in response.json()
    assert create_vm.await_args
    assert sorted(create_vm.await_args.kwargs["env"]) == PROXY_VARIABLES
    added = await client.post(
        f"/hosts/{response.json()['id']}/secrets", headers=AUTH, json={"secrets": {"mail": MAIL}}
    )
    assert added.status_code == 201


async def test_another_service_account_cannot_add_a_secret(client: AsyncClient) -> None:
    await issue(client, "account-a")
    account_b = await issue(client, "account-b")
    host_id = await _create_host(service_account="account-a")

    response = await client.post(
        f"/hosts/{host_id}/secrets", headers=account_b, json={"secrets": {"mail": MAIL}}
    )

    assert response.status_code == 404
    assert response.json()["error_code"] == "NOT_FOUND"
    assert await _stored_secrets(host_id) == {}


async def test_a_host_that_accepts_secrets_needs_the_proxy(
    client: AsyncClient, stub_provider: StubVMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "secrets_proxy_url", "")

    response = await client.post(
        "/hosts", headers=AUTH, json={"provider": "stub", "accepts_secrets": True}
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "SECRETS_PROXY_NOT_CONFIGURED"


async def test_a_provider_that_holds_the_value_refuses_a_host_that_accepts_secrets(
    client: AsyncClient, stub_provider: StubVMProvider
) -> None:
    stub_provider.secrets = RecordingInjection()

    response = await client.post(
        "/hosts", headers=AUTH, json={"provider": "stub", "accepts_secrets": True}
    )

    assert response.status_code == 400
    assert "gives no secret to a running host" in response.json()["detail"]


async def test_a_host_that_accepts_secrets_does_not_claim_a_warm_host(
    client: AsyncClient, stub_provider: StubVMProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Settings, "get_pool_targets", lambda self: {"stub": 1})
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr("hosts.service.HostService._try_claim_pool_host", claim)
    monkeypatch.setattr("hosts.service.HostService.provision", AsyncMock())

    plain = await client.post("/hosts", headers=AUTH, json={"provider": "stub"})
    accepting = await client.post(
        "/hosts", headers=AUTH, json={"provider": "stub", "accepts_secrets": True}
    )

    assert (plain.status_code, accepting.status_code) == (201, 201)
    claim.assert_awaited_once()
