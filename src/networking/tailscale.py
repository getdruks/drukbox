import asyncio
import contextlib
import contextvars
import logging
import time
from dataclasses import dataclass
from typing import Any, Self

import httpx
from opentelemetry.instrumentation.utils import suppress_instrumentation

from .tailscale_settings import TailscaleSettings

logger = logging.getLogger(__name__)


class NetworkError(RuntimeError):
    """Base error for networking concerns."""


class NetworkAuthError(NetworkError):
    """Authentication/authorization failed against the network provider."""


class NetworkTransportError(NetworkError):
    """Transport or response error talking to the network provider."""


class DeviceDiscoveryTimeoutError(NetworkError):
    """Tailscale never reported the expected device within the timeout."""


@dataclass(frozen=True)
class TailscaleDevice:
    id: str
    hostname: str


class TailscaleAPI:
    base_url = "https://api.tailscale.com"
    access_token_expiry_buffer_seconds = 60

    def __init__(
        self,
        *,
        oauth_client_id: str,
        oauth_client_secret: str,
        tailnet: str,
        auth_key_tags: tuple[str, ...],
        timeout: float,
        connect_timeout: float = 5.0,
    ) -> None:
        self.oauth_client_id = oauth_client_id
        self.oauth_client_secret = oauth_client_secret
        self.tailnet = tailnet
        self.auth_key_tags = auth_key_tags
        self.timeout = httpx.Timeout(timeout, connect=connect_timeout)
        self._client: httpx.AsyncClient | None = None
        self._access_token = None
        self._access_token_expires_at = 0.0

    @classmethod
    def from_settings(cls, settings: TailscaleSettings) -> Self:
        return cls(
            oauth_client_id=settings.oauth_client_id,
            oauth_client_secret=settings.oauth_client_secret,
            tailnet=settings.tailnet,
            auth_key_tags=settings.auth_tags,
            timeout=settings.api_timeout,
        )

    async def get_access_token(self) -> str:
        now = time.monotonic()

        if self._access_token and now < self._access_token_expires_at:
            return self._access_token

        payload = {
            "client_id": self.oauth_client_id,
            "client_secret": self.oauth_client_secret,
            "grant_type": "client_credentials",
        }

        response = await self._request(
            "POST",
            "/api/v2/oauth/token",
            data=payload,
            headers={"Accept": "application/json"},
        )
        expires_in = int(str(response["expires_in"]))
        self._access_token = str(response["access_token"])
        self._access_token_expires_at = now + expires_in - self.access_token_expiry_buffer_seconds
        return self._access_token

    async def create_auth_key(self, *, description: str) -> str:
        access_token = await self.get_access_token()
        payload = {
            "keyType": "auth",
            "description": description,
            "expirySeconds": 86400,
            "capabilities": {
                "devices": {
                    "create": {
                        "reusable": False,
                        "ephemeral": True,
                        "preauthorized": True,
                        "tags": list(self.auth_key_tags),
                    }
                }
            },
        }
        response = await self._request(
            "POST",
            f"/api/v2/tailnet/{self.tailnet}/keys",
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )
        return str(response["key"])

    async def list_devices(self) -> list[TailscaleDevice]:
        access_token = await self.get_access_token()
        # fields=default keeps the response payload small — we only need
        # nodeId + hostname, and the full response includes route ads, key
        # expiry, etc. that we don't read here.
        response: Any = await self._request(
            "GET",
            f"/api/v2/tailnet/{self.tailnet}/devices",
            params={"fields": "default"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )
        return [
            TailscaleDevice(id=device["nodeId"], hostname=device["hostname"])
            for device in response["devices"]
        ]

    async def delete_device(self, device_id: str) -> None:
        access_token = await self.get_access_token()

        response = await self._send(
            "DELETE",
            f"/api/v2/device/{device_id}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )

        if response.status_code == 404:
            # Treat not-found as success: ephemeral devices auto-delete after
            # going offline, retries are legitimate, and operator cleanup via
            # the admin console can race us. The caller wants "this device is
            # gone" and 404 satisfies that.
            return

        if response.status_code not in {200, 204}:
            detail = response.text.strip()
            if not detail:
                detail = f"Tailscale API request failed with status {response.status_code}"
            raise NetworkTransportError(detail)

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, object]:
        response = await self._send(
            method,
            path,
            data=data,
            json=json,
            params=params,
            headers=headers,
        )

        try:
            response_data: dict[str, object] = response.json()
        except ValueError as exc:
            raise NetworkTransportError("Tailscale API returned non-JSON output") from exc

        if response.status_code >= 400:
            # Tailscale's REST API uses {"message": ...}; the OAuth token endpoint
            # uses {"error": ...}. Fall back to the raw body (always non-empty
            # here — we already parsed it as JSON) rather than KeyError out.
            detail = (
                response_data.get("message") or response_data.get("error") or response.text.strip()
            )
            raise NetworkTransportError(
                f"Tailscale API request failed with status {response.status_code}: {detail}"
            )
        return response_data

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._get_client().request(method, path, **kwargs)
        except httpx.RequestError as exc:
            raise NetworkTransportError(f"Tailscale API transport failed: {exc}") from exc

        if response.status_code == 401:
            raise NetworkAuthError("Tailscale API authentication failed")

        if response.status_code == 403:
            raise NetworkAuthError("Tailscale API request was rejected by access control")

        return response

    def _get_client(self) -> httpx.AsyncClient:
        if not self._client:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)
        return self._client


class _DeviceWaiter:
    """One shared poller resolves many hostname waiters.

    Each provision registers ``(hostname → Future)`` and awaits it; a single
    background task polls ``list_devices()`` and resolves matching Futures.
    Collapses N concurrent provisions' independent pollers into one shared
    listing — under burst that's the difference between 1 API call per tick
    and N.
    """

    def __init__(self, api: TailscaleAPI, *, poll_interval: float = 2.0) -> None:
        self._api = api
        self._poll_interval = poll_interval
        self._waiters: dict[str, asyncio.Future[str]] = {}
        self._task: asyncio.Task[None] | None = None

    async def wait_for(self, host_name: str, timeout: float) -> str:
        if not self._task or self._task.done():
            # The polls serve every waiter, so they belong to the trace of none.
            self._task = asyncio.create_task(self._poll(), context=contextvars.Context())
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Hostnames are uuid7-derived and unique per provision; concurrent
        # waiters on the same hostname don't happen in practice.
        self._waiters[host_name] = fut
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError as exc:
            raise DeviceDiscoveryTimeoutError(
                f"Tailscale did not surface device for hostname {host_name!r} within {timeout}s"
            ) from exc
        finally:
            self._waiters.pop(host_name, None)

    async def _poll(self) -> None:
        # Exit when no one's waiting so the process isn't hammering the
        # Tailscale API forever after the last provision finishes; `wait_for`
        # spawns a fresh task next time someone shows up.
        while self._waiters:
            try:
                # Outside a trace, each poll would start one of its own.
                with suppress_instrumentation():
                    devices = await self._api.list_devices()
            except NetworkAuthError as exc:
                # Auth failures don't heal on retry; fail every waiter now so a
                # bad token surfaces as itself rather than a discovery timeout.
                for fut in self._waiters.values():
                    if not fut.done():
                        fut.set_exception(exc)
                return
            except NetworkTransportError as exc:
                # Transient transport/listing errors: log and retry within the
                # caller's timeout budget.
                logger.warning("tailscale list_devices failed: %s", exc)
            else:
                # The set_result loop is sync — no awaits between checking
                # `not fut.done()` and resolving, so a concurrent timeout
                # can't race the resolution.
                for device in devices:
                    fut = self._waiters.get(device.hostname)
                    if fut and not fut.done():
                        fut.set_result(device.id)
            await asyncio.sleep(self._poll_interval)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


class Tailscale:
    """High-level Tailscale operations consumed by HostService.

    Wraps :class:`TailscaleAPI` so callers think in terms of
    "issue join credentials" / "release device" rather than raw HTTP.
    """

    diagnose_hint = "check_tailscale_oauth_and_api_reachability"

    def __init__(self, api: TailscaleAPI, *, poll_interval: float = 2.0) -> None:
        self.api = api
        self._waiter = _DeviceWaiter(api, poll_interval=poll_interval)

    @classmethod
    def from_settings(cls) -> Self | None:
        """None when the deployment has no tailnet."""
        settings = TailscaleSettings()
        if settings.tailnet:
            return cls(TailscaleAPI.from_settings(settings))

    async def issue_join_credentials(self, *, host_name: str) -> dict[str, str]:
        auth_key = await self.api.create_auth_key(description=f"drukbox {host_name}")
        return {
            "TAILSCALE_AUTHKEY": auth_key,
            "TAILSCALE_HOSTNAME": host_name,
            # A node may only advertise tags that its key carries.
            "TAILSCALE_ADVERTISE_TAGS": ",".join(self.api.auth_key_tags),
        }

    async def release_device(self, device_ref: str) -> None:
        await self.api.delete_device(device_ref)

    async def wait_for_device(self, *, host_name: str, timeout: float) -> str:
        return await self._waiter.wait_for(host_name, timeout)

    def build_ssh_host(self, name: str) -> str:
        return f"{name}.{self.api.tailnet}"

    async def diagnose(self) -> str:
        # list_devices does the work: OAuth exchange, tailnet path, and a
        # signed API call all on the same hop. If it succeeds, we can mint
        # keys and discover devices.
        devices = await self.api.list_devices()
        return f"tailnet={self.api.tailnet} devices={len(devices)}"

    async def aclose(self) -> None:
        await self._waiter.aclose()
        await self.api.aclose()
