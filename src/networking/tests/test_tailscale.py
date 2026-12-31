import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanContext

from networking import tailscale


def _api() -> tailscale.TailscaleAPI:
    return tailscale.TailscaleAPI(
        oauth_client_id="client-id",
        oauth_client_secret="secret",
        tailnet="example.ts.net",
        auth_key_tags=("tag:sandbox",),
        timeout=30,
    )


@respx.mock(base_url="https://api.tailscale.com")
async def test_create_auth_key_posts_tailscale_key_payload(respx_mock):
    respx_mock.post("/api/v2/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "access-token", "expires_in": 3600}),
    )
    keys_route = respx_mock.post("/api/v2/tailnet/example.ts.net/keys").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "key-id",
                "key": "tskey-secret",
                "description": "auto host",
                "keyType": "auth",
            },
        ),
    )

    api = _api()
    auth_key = await api.create_auth_key(description="auto host")

    assert auth_key == "tskey-secret"
    assert keys_route.called
    request_body = keys_route.calls.last.request.read()
    payload = json.loads(request_body)
    assert payload == {
        "keyType": "auth",
        "description": "auto host",
        "expirySeconds": 86400,
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False,
                    "ephemeral": True,
                    "preauthorized": True,
                    "tags": ["tag:sandbox"],
                }
            }
        },
    }
    assert keys_route.calls.last.request.headers["authorization"] == "Bearer access-token"


@respx.mock(base_url="https://api.tailscale.com")
async def test_get_access_token_reuses_cached_token(respx_mock):
    token_route = respx_mock.post("/api/v2/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "access-token", "expires_in": 3600}),
    )

    api = _api()
    assert await api.get_access_token() == "access-token"
    assert await api.get_access_token() == "access-token"

    assert token_route.call_count == 1


@pytest.mark.parametrize("status_code", [200, 204])
@respx.mock(base_url="https://api.tailscale.com")
async def test_delete_device_uses_device_endpoint(respx_mock, status_code):
    respx_mock.post("/api/v2/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "access-token", "expires_in": 3600}),
    )
    delete_route = respx_mock.delete("/api/v2/device/n123CNTRL").mock(
        return_value=httpx.Response(status_code),
    )

    api = _api()
    await api.delete_device("n123CNTRL")

    assert delete_route.called
    assert delete_route.calls.last.request.headers["authorization"] == "Bearer access-token"


@respx.mock(base_url="https://api.tailscale.com")
async def test_delete_device_treats_404_as_success(respx_mock):
    # Ephemeral devices auto-delete, retries are legitimate, and operator
    # cleanup via the admin console can race us. delete_device must treat
    # not-found as "this device is gone, the caller's intent is satisfied"
    # — otherwise any host whose Tailscale device was reaped out-of-band
    # can never be cleanly torn down via the drukbox API.
    respx_mock.post("/api/v2/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "access-token", "expires_in": 3600}),
    )
    delete_route = respx_mock.delete("/api/v2/device/n-already-gone").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"}),
    )

    api = _api()
    await api.delete_device("n-already-gone")  # must not raise.

    assert delete_route.called


@respx.mock(base_url="https://api.tailscale.com")
async def test_request_maps_tailscale_auth_error(respx_mock):
    respx_mock.post("/path").mock(
        return_value=httpx.Response(401, json={"message": "bad auth"}),
    )

    api = _api()
    with pytest.raises(tailscale.NetworkAuthError):
        await api._request("POST", "/path", headers={})


@respx.mock(base_url="https://api.tailscale.com")
async def test_request_maps_json_error_without_message(respx_mock):
    # The OAuth token endpoint returns {"error": ...} instead of {"message": ...};
    # a missing "message" must still surface as NetworkTransportError, not KeyError.
    respx_mock.post("/path").mock(
        return_value=httpx.Response(400, json={"error": "invalid_client"}),
    )

    api = _api()
    with pytest.raises(tailscale.NetworkTransportError, match="invalid_client"):
        await api._request("POST", "/path", headers={})


@respx.mock(base_url="https://api.tailscale.com")
async def test_request_rejects_non_json_response(respx_mock):
    respx_mock.post("/path").mock(
        return_value=httpx.Response(500, content=b"not json"),
    )

    api = _api()
    with pytest.raises(tailscale.NetworkTransportError, match="non-JSON"):
        await api._request("POST", "/path", headers={})


def _make_tailscale(api: object) -> tailscale.Tailscale:
    return tailscale.Tailscale(api)  # type: ignore[arg-type]


def _fast_tailscale(api: object) -> tailscale.Tailscale:
    # The shared `_DeviceWaiter` polls on the cadence configured at
    # construction time; tests that exercise the polling loop need a tight
    # interval so they don't sit on the default 2s sleep.
    return tailscale.Tailscale(api, poll_interval=0.01)  # type: ignore[arg-type]


async def test_issue_join_credentials_returns_authkey_env() -> None:
    api = SimpleNamespace(
        tailnet="example.ts.net",
        auth_key_tags=("tag:druks-sandbox", "tag:other"),
        create_auth_key=AsyncMock(return_value="tskey-secret"),
    )
    network = _make_tailscale(api)

    creds = await network.issue_join_credentials(host_name="sb-1234")

    api.create_auth_key.assert_awaited_once_with(description="drukbox sb-1234")
    assert creds == {
        "TAILSCALE_AUTHKEY": "tskey-secret",
        "TAILSCALE_HOSTNAME": "sb-1234",
        "TAILSCALE_ADVERTISE_TAGS": "tag:druks-sandbox,tag:other",
    }


async def test_release_device_delegates_to_api() -> None:
    api = SimpleNamespace(
        tailnet="example.ts.net",
        delete_device=AsyncMock(),
    )
    network = _make_tailscale(api)

    await network.release_device("n123CNTRL")
    api.delete_device.assert_awaited_once_with("n123CNTRL")


def test_build_ssh_host_appends_tailnet() -> None:
    api = SimpleNamespace(tailnet="example.ts.net")
    network = _make_tailscale(api)

    assert network.build_ssh_host("sb-1234") == "sb-1234.example.ts.net"


async def test_aclose_delegates_to_api() -> None:
    api = SimpleNamespace(tailnet="example.ts.net", aclose=AsyncMock())
    network = _make_tailscale(api)

    await network.aclose()
    api.aclose.assert_awaited_once_with()


def test_from_settings_constructs_with_tailscale_api() -> None:
    network = tailscale.Tailscale.from_settings()
    assert network
    assert network.api.tailnet == "example.ts.net"
    assert network.api.auth_key_tags == ("tag:sandbox",)


@respx.mock(base_url="https://api.tailscale.com")
async def test_list_devices_returns_hostname_and_node_id(respx_mock):
    respx_mock.post("/api/v2/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "access-token", "expires_in": 3600}),
    )
    respx_mock.get("/api/v2/tailnet/example.ts.net/devices").mock(
        return_value=httpx.Response(
            200,
            json={
                "devices": [
                    {"nodeId": "n111AAA", "hostname": "sb-aaa"},
                    {"nodeId": "n222BBB", "hostname": "sb-bbb"},
                ],
            },
        ),
    )

    api = _api()
    devices = await api.list_devices()

    assert devices == [
        tailscale.TailscaleDevice(id="n111AAA", hostname="sb-aaa"),
        tailscale.TailscaleDevice(id="n222BBB", hostname="sb-bbb"),
    ]


async def test_wait_for_device_returns_device_id_when_hostname_matches() -> None:
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(
            return_value=[
                tailscale.TailscaleDevice(id="n111", hostname="sb-other"),
                tailscale.TailscaleDevice(id="n222", hostname="sb-target"),
            ],
        ),
    )
    network = _fast_tailscale(api)

    device_id = await network.wait_for_device(host_name="sb-target", timeout=1.0)
    await network.aclose()

    assert device_id == "n222"
    api.list_devices.assert_awaited_once()


async def test_wait_for_device_polls_until_device_appears() -> None:
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(
            side_effect=[
                [],
                [tailscale.TailscaleDevice(id="n222", hostname="sb-other")],
                [tailscale.TailscaleDevice(id="n333", hostname="sb-target")],
            ],
        ),
    )
    network = _fast_tailscale(api)

    device_id = await network.wait_for_device(host_name="sb-target", timeout=1.0)
    await network.aclose()

    assert device_id == "n333"
    assert api.list_devices.await_count == 3


async def test_wait_for_device_raises_after_timeout() -> None:
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(return_value=[]),
    )
    network = _fast_tailscale(api)

    with pytest.raises(tailscale.DeviceDiscoveryTimeoutError):
        await network.wait_for_device(host_name="sb-never", timeout=0.05)
    await network.aclose()


async def test_wait_for_device_swallows_transient_network_errors() -> None:
    # A flaky Tailscale API shouldn't abort a provisioning task: the next poll
    # gets another shot before the timeout fires.
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(
            side_effect=[
                tailscale.NetworkTransportError("boom"),
                [tailscale.TailscaleDevice(id="n777", hostname="sb-recovered")],
            ],
        ),
    )
    network = _fast_tailscale(api)

    device_id = await network.wait_for_device(host_name="sb-recovered", timeout=1.0)
    await network.aclose()

    assert device_id == "n777"
    assert api.list_devices.await_count == 2


async def test_wait_for_device_fails_fast_on_auth_error() -> None:
    # A bad OAuth token won't heal on retry, so the waiter must surface the auth
    # error immediately instead of sitting until the discovery timeout and
    # misreporting broken credentials as a missing device.
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(side_effect=tailscale.NetworkAuthError("bad token")),
    )
    network = _fast_tailscale(api)

    with pytest.raises(tailscale.NetworkAuthError, match="bad token"):
        await network.wait_for_device(host_name="sb-a", timeout=1.0)
    await network.aclose()


async def test_wait_for_device_shares_listing_across_concurrent_waiters() -> None:
    # Four concurrent waiters share one list_devices() call per poll cycle.
    api = SimpleNamespace(
        tailnet="example.ts.net",
        aclose=AsyncMock(),
        list_devices=AsyncMock(
            return_value=[
                tailscale.TailscaleDevice(id="n1", hostname="sb-a"),
                tailscale.TailscaleDevice(id="n2", hostname="sb-b"),
                tailscale.TailscaleDevice(id="n3", hostname="sb-c"),
                tailscale.TailscaleDevice(id="n4", hostname="sb-d"),
            ],
        ),
    )
    network = _fast_tailscale(api)

    results = await asyncio.gather(
        network.wait_for_device(host_name="sb-a", timeout=1.0),
        network.wait_for_device(host_name="sb-b", timeout=1.0),
        network.wait_for_device(host_name="sb-c", timeout=1.0),
        network.wait_for_device(host_name="sb-d", timeout=1.0),
    )
    await network.aclose()

    assert results == ["n1", "n2", "n3", "n4"]
    api.list_devices.assert_awaited_once()


async def test_the_shared_poll_runs_outside_the_trace_of_its_first_waiter() -> None:
    polled_in: list[SpanContext] = []

    async def list_devices() -> list[tailscale.TailscaleDevice]:
        polled_in.append(trace.get_current_span().get_span_context())
        return [tailscale.TailscaleDevice(id="n1", hostname="sb-a")]

    network = _fast_tailscale(SimpleNamespace(aclose=AsyncMock(), list_devices=list_devices))

    with TracerProvider().get_tracer("test").start_as_current_span("wait_for_device"):
        await network.wait_for_device(host_name="sb-a", timeout=1.0)
    await network.aclose()

    assert not polled_in[0].is_valid
