import asyncio
import base64
import hashlib
import hmac
import time
from collections.abc import Generator
from datetime import datetime
from typing import Any, Self

import httpx

from .exceptions import ExoscaleProviderError, ExoscaleTransportError, ExoscaleVMNotFoundError
from .settings import ExoscaleSettings

_RUN_TO_IP_TIMEOUT_SECONDS = 300
_RUN_TO_IP_POLL_SECONDS = 3.0
_SIGNATURE_TTL_SECONDS = 600


class ExoscaleAuth(httpx.Auth):
    def __init__(self, api_key: str, api_secret: str) -> None:
        self.api_key = api_key
        self.api_secret = api_secret.encode("utf-8")

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        expires = int(time.time()) + _SIGNATURE_TTL_SECONDS
        # The two empty lines are the signed query args and the signed headers.
        message_parts = [
            f"{request.method} {request.url.path}".encode(),
            request.read(),
            b"",
            b"",
            str(expires).encode("utf-8"),
        ]
        auth_header = f"EXO2-HMAC-SHA256 credential={self.api_key},expires={expires}"

        signature = hmac.HMAC(
            self.api_secret,
            msg=b"\n".join(message_parts),
            digestmod=hashlib.sha256,
        ).digest()
        auth_header += f",signature={base64.standard_b64encode(signature).decode('utf-8')}"
        request.headers["Authorization"] = auth_header
        yield request


class ExoscaleAPI:
    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        zone: str,
        instance_type: str,
        disk_gb: int,
        timeout: float = 30.0,
        connect_timeout: float = 5.0,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.instance_type = instance_type
        self.disk_gb = disk_gb
        self.base_url = f"https://api-{zone}.exoscale.com/v2"
        self.timeout = httpx.Timeout(timeout, connect=connect_timeout)
        self._client: httpx.AsyncClient | None = None

    @classmethod
    def from_settings(cls, settings: ExoscaleSettings) -> Self:
        return cls(
            api_key=settings.api_key,
            api_secret=settings.api_secret,
            zone=settings.zone,
            instance_type=settings.instance_type,
            disk_gb=settings.disk_gb,
            timeout=settings.api_timeout,
        )

    async def ensure_ssh_key(self, *, name: str, public_key: str) -> None:
        try:
            await self._request("GET", f"/ssh-key/{name}")
        except ExoscaleVMNotFoundError:
            await self._request(
                "POST",
                "/ssh-key",
                json={"name": name, "public-key": public_key},
            )

    async def delete_ssh_key(self, name: str) -> None:
        try:
            await self._request("DELETE", f"/ssh-key/{name}")
        except ExoscaleVMNotFoundError:
            return

    async def create_instance(
        self,
        *,
        name: str,
        image: str,
        ssh_key_name: str,
        user_data: str,
        labels: dict[str, str],
        instance_type: str | None = None,
        disk_gb: int | None = None,
    ) -> str:
        # create-instance takes template-ref/instance-type-ref, which are
        # {id}-only — names must be resolved first. The zone is selected by the
        # zonal base_url; the body has no zone field.
        body: dict[str, Any] = {
            "name": name,
            "template": {"id": await self._resolve_template_id(image)},
            "instance-type": {
                "id": await self._resolve_instance_type_id(instance_type or self.instance_type)
            },
            "disk-size": disk_gb or self.disk_gb,
            "ssh-key": {"name": ssh_key_name},
            "labels": labels,
            "user-data": base64.standard_b64encode(user_data.encode("utf-8")).decode("utf-8"),
        }
        response = await self._request("POST", "/instance", json=body)
        return str(response["reference"]["id"])

    async def _resolve_template_id(self, name: str) -> str:
        # Successive builds of the same template share a name; pick the newest
        # created-at so provisioning tracks the latest published build.
        response = await self._request("GET", "/template")
        if matches := [t for t in response["templates"] if t.get("name") == name]:
            newest = max(matches, key=lambda t: datetime.fromisoformat(t["created-at"]))
            return str(newest["id"])
        raise ExoscaleProviderError(f"no Exoscale template named {name!r}")

    async def _resolve_instance_type_id(self, name: str) -> str:
        # list-instance-types items carry no name field — "standard.medium"
        # is "{family}.{size}".
        response = await self._request("GET", "/instance-type")
        for item in response["instance-types"]:
            if f"{item.get('family')}.{item.get('size')}" == name:
                return str(item["id"])
        raise ExoscaleProviderError(f"no Exoscale instance type named {name!r}")

    async def wait_for_running_with_ip(self, instance_id: str) -> str:
        deadline = time.monotonic() + _RUN_TO_IP_TIMEOUT_SECONDS
        while True:
            instance = await self._request("GET", f"/instance/{instance_id}")
            if instance["state"] == "running" and (ip := instance.get("public-ip")):
                return ip
            if time.monotonic() >= deadline:
                raise ExoscaleTransportError(
                    f"instance {instance_id} did not reach running with a public IP "
                    f"within {_RUN_TO_IP_TIMEOUT_SECONDS}s",
                )
            await asyncio.sleep(_RUN_TO_IP_POLL_SECONDS)

    async def find_instance_id_by_name(self, name: str) -> str | None:
        response = await self._request("GET", "/instance")
        for instance in response["instances"]:
            if instance.get("name") == name:
                return str(instance["id"])
        return None

    async def delete_instance(self, instance_id: str) -> None:
        try:
            await self._request("DELETE", f"/instance/{instance_id}")
        except ExoscaleVMNotFoundError:
            return

    async def list_instances_count(self) -> int:
        response = await self._request("GET", "/instance")
        return len(response["instances"])

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._get_client().request(method, path, json=json)
        except httpx.RequestError as exc:
            raise ExoscaleTransportError(f"Exoscale API transport failed: {exc}") from exc

        if response.status_code == 404:
            raise ExoscaleVMNotFoundError(_error_message(response))

        if response.status_code >= 400:
            raise ExoscaleTransportError(
                f"Exoscale API request failed with status {response.status_code}: "
                f"{_error_message(response)}"
            )

        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ExoscaleTransportError("Exoscale API returned non-JSON output") from exc

    def _get_client(self) -> httpx.AsyncClient:
        if not self._client:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                auth=ExoscaleAuth(self.api_key, self.api_secret),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
        return self._client


def _error_message(response: httpx.Response) -> str:
    try:
        error = response.json()["message"]
        return str(error)
    except (ValueError, KeyError, TypeError):
        return response.text.strip() or f"status {response.status_code}"
