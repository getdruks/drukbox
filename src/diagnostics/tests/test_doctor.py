import asyncio
import contextlib
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from api.app import app
from networking.tailscale import Tailscale
from providers.exe.provider import ExeProvider
from providers.registry import reset_vm_provider_cache
from secrets_exchange.client import SecretsExchange


@pytest.fixture(autouse=True)
def _reset_doctor_state() -> None:
    # Tests install class-method patches and instantiate providers lazily;
    # clear cached singletons + the lifespan-installed tailscale slot so a
    # previous test's bindings don't leak in. The FastAPI app is module-scoped
    # so app.state survives between tests.
    reset_vm_provider_cache()
    with contextlib.suppress(KeyError):
        del app.state.tailscale


async def test_doctor_requires_service_auth(client) -> None:
    """No bearer token — endpoint returns 401."""
    response = await client.get("/doctor")
    assert response.status_code == 401


async def test_doctor_rejects_unknown_token(client) -> None:
    """An unrecognised token returns 403, not 401."""
    response = await client.get(
        "/doctor",
        headers={"Authorization": "Bearer not-our-token"},
    )
    assert response.status_code == 403


async def test_doctor_reports_ok_when_all_probes_pass(client) -> None:
    """Happy path: flat names, ok=True, no hint on the checks."""
    with (
        patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")),
        patch.object(Tailscale, "diagnose", new=AsyncMock(return_value="tailnet ok")),
    ):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["active_provider"] == "exe"
    assert body["tailnet"] is True
    assert [check["name"] for check in body["checks"]] == [
        "db",
        "provider",
        "exchange",
        "tailscale",
    ]
    # ast-grep-ignore: truthiness
    assert all(check["hint"] is None for check in body["checks"])
    db = next(check for check in body["checks"] if check["name"] == "db")
    assert db["detail"] == "select 1 -> 1"
    provider = next(check for check in body["checks"] if check["name"] == "provider")
    assert provider["detail"] == "exe ok"


async def test_doctor_propagates_failure_with_owner_hint(client) -> None:
    """A failed probe surfaces with the owner-specific hint."""
    with (
        patch.object(
            Tailscale,
            "diagnose",
            new=AsyncMock(side_effect=RuntimeError("401 Unauthorized")),
        ),
        patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")),
    ):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    tailscale = next(check for check in body["checks"] if check["name"] == "tailscale")
    assert tailscale["status"] == "fail"
    assert tailscale["hint"] == "check_tailscale_oauth_and_api_reachability"


async def test_doctor_omits_tailscale_off_the_tailnet(client, monkeypatch) -> None:
    """A provider off the tailnet has no tailscale row at all."""
    monkeypatch.setenv("EXE_TAILNET", "false")

    with patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert body["tailnet"] is False
    assert [check["name"] for check in body["checks"]] == ["db", "provider", "exchange"]


async def test_doctor_fails_tailscale_without_tailscale_settings(
    client, no_tailscale_settings: None
) -> None:
    """A provider on the tailnet fails the tailscale check when the settings are unset."""
    with patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert body["ok"] is False
    tailscale = next(check for check in body["checks"] if check["name"] == "tailscale")
    assert tailscale["status"] == "fail"
    assert "TAILSCALE_TAILNET" in tailscale["detail"]


async def test_doctor_reports_provider_construction_failure(client) -> None:
    """If the provider can't even be constructed, /doctor stays 200 with a failed
    provider check and a generic hint — not an unstructured 500."""
    with (
        patch(
            "diagnostics.api.get_vm_provider",
            side_effect=RuntimeError("EXE_API_TOKEN missing"),
        ),
        patch.object(Tailscale, "diagnose", new=AsyncMock(return_value="tailnet ok")),
    ):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert body["active_provider"] == "exe"
    provider = next(check for check in body["checks"] if check["name"] == "provider")
    assert provider["status"] == "fail"
    assert provider["hint"] == "check_provider_configuration"
    assert "EXE_API_TOKEN missing" in provider["detail"]


async def test_doctor_reports_tailscale_construction_failure(client) -> None:
    """A Tailscale construction failure (bad config) stays 200 with a failed
    tailscale check and its hint, not a 500."""
    with (
        patch(
            "diagnostics.api.Tailscale.from_settings",
            side_effect=RuntimeError("bad tailscale config"),
        ),
        patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")),
    ):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    tailscale = next(check for check in body["checks"] if check["name"] == "tailscale")
    assert tailscale["status"] == "fail"
    assert tailscale["hint"] == "check_tailscale_oauth_and_api_reachability"
    assert "bad tailscale config" in tailscale["detail"]


async def test_doctor_provider_probe_uses_the_provider_probe_timeout(client) -> None:
    """The provider probe is time-boxed by the budget the provider declares."""

    async def slow_diagnose(self) -> str:
        await asyncio.sleep(0.05)
        return "slow but healthy"

    with (
        patch.object(ExeProvider, "diagnose_timeout_seconds", 0.01),
        patch.object(ExeProvider, "diagnose", new=slow_diagnose),
        patch.object(Tailscale, "diagnose", new=AsyncMock(return_value="tailnet ok")),
    ):
        response = await client.get(
            "/doctor",
            headers={"Authorization": "Bearer service-token"},
        )

    provider = next(check for check in response.json()["checks"] if check["name"] == "provider")
    assert provider["status"] == "fail"
    assert provider["detail"] == "timed out after 0.01s"


@pytest.fixture(autouse=True)
def exchange_health(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    diagnose = AsyncMock(return_value="exchange healthy")
    monkeypatch.setattr(SecretsExchange, "diagnose", diagnose)
    return diagnose


async def test_doctor_reports_exchange_failure(client, exchange_health: AsyncMock) -> None:
    exchange_health.side_effect = httpx.ConnectError("connection refused")

    with (
        patch.object(ExeProvider, "diagnose", new=AsyncMock(return_value="exe ok")),
        patch.object(Tailscale, "diagnose", new=AsyncMock(return_value="tailnet ok")),
    ):
        response = await client.get("/doctor", headers={"Authorization": "Bearer service-token"})

    assert response.status_code == 200
    assert response.json()["ok"] is False
    exchange = next(check for check in response.json()["checks"] if check["name"] == "exchange")
    assert exchange["status"] == "fail"
    assert exchange["hint"] == SecretsExchange.diagnose_hint
