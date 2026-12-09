import asyncio
import contextlib
import logging
import re
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

from . import exceptions
from .settings import BoatSettings

logger = logging.getLogger(__name__)

# Every attempt reuses one idempotency key, so a lost response cannot allocate twice.
CREATE_RETRIES = 2
# Seconds before Boat stops a command. 600 is the longest Boat allows.
COMMAND_TIMEOUT = 120
LONGEST_COMMAND_TIMEOUT = 600


class BoatAPI:
    def __init__(self, settings: BoatSettings) -> None:
        self.settings = settings
        self.client = httpx.AsyncClient(
            base_url=settings.api_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {settings.api_token}"},
            timeout=httpx.Timeout(settings.api_timeout, connect=5),
        )

    async def create_sandbox(
        self, name: str, *, image: str, instance_type: str, snapshots: bool = False
    ) -> str:
        """Boat can save only a sandbox created with ``snapshots``."""
        body: dict[str, Any] = {
            "name": name,
            "type": instance_type,
            "ttlSeconds": None,
            "noEnv": True,
            "snapshots": snapshots,
        }
        if image != "default":
            body["from"] = image
        headers = {"Idempotency-Key": str(uuid5(NAMESPACE_URL, name))}
        for _ in range(CREATE_RETRIES):
            with contextlib.suppress(exceptions.BoatTransportError):
                payload = await self.request("POST", "sandboxes", json=body, headers=headers)
                return payload["sandbox"]["id"]
            await asyncio.sleep(1)
        payload = await self.request("POST", "sandboxes", json=body, headers=headers)
        return payload["sandbox"]["id"]

    async def wait_ready(self, sandbox_id: str) -> None:
        try:
            async with asyncio.timeout(self.settings.provision_timeout):
                while True:
                    sandbox = (await self.request("GET", f"sandboxes/{sandbox_id}"))["sandbox"]
                    if sandbox["state"] in {"ready", "idle", "running"}:
                        if sandbox["archiveAfter"]:
                            raise exceptions.BoatCommandError(
                                "Boat did not disable automatic archival"
                            )
                        return
                    if sandbox["state"] in {"error", "cancelled", "archived", "archiving"}:
                        raise exceptions.BoatCommandError(
                            f"Boat sandbox entered state {sandbox['state']}"
                        )
                    await asyncio.sleep(1)
        except TimeoutError as exc:
            raise exceptions.BoatTransportError("Boat sandbox did not become ready") from exc

    async def configure_ssh(self, sandbox_id: str, public_key: str) -> tuple[str, int, str, str]:
        """The host, port, and user that accept the key, and the sandbox's host key."""
        ssh = await self.request("POST", f"sandboxes/{sandbox_id}/sshkey", json={"key": public_key})
        if endpoint := ssh.get("sshEndpoint"):
            host, _, port = endpoint.rpartition(":")
            return host, int(port), ssh["sshUser"], ssh["hostKey"]
        if ssh["machineIp"]:
            return ssh["machineIp"], 22, ssh["sshUser"], ssh["hostKey"]
        raise exceptions.BoatCommandError("Boat returned no SSH address")

    async def run_command(self, sandbox_id: str, command: str, *, timeout_seconds: int) -> None:
        result = await self.request(
            "POST",
            f"sandboxes/{sandbox_id}/commands",
            json={"command": command, "timeoutSeconds": timeout_seconds},
            timeout=timeout_seconds + 10,
        )
        if result["timedOut"] or result["exitCode"] != 0 or not result["success"]:
            raise exceptions.BoatCommandError("Boat sandbox command failed")

    async def save_snapshot(self, sandbox_id: str, name: str) -> None:
        """Return once the snapshot is ready. A failed save deletes what it left,
        since no template references it."""
        await self.request("POST", "saved-snapshots", json={"sandboxId": sandbox_id, "name": name})
        try:
            await self.wait_snapshot_ready(name)
        except BaseException:
            try:
                await self.delete_snapshot(name)
            except exceptions.BoatNotFoundError:
                pass
            except exceptions.BoatError:
                # Boat refuses to delete a snapshot that is still saving.
                logger.exception("Boat snapshot of a failed save was not deleted: name=%s", name)
            raise

    async def wait_snapshot_ready(self, name: str) -> None:
        try:
            async with asyncio.timeout(self.settings.snapshot_timeout):
                while True:
                    snapshot = (await self.request("GET", f"saved-snapshots/{name}"))["snapshot"]
                    if snapshot["status"] == "ready":
                        return
                    if snapshot["status"] != "saving":
                        raise exceptions.BoatCommandError(
                            f"Boat snapshot {name} is {snapshot['status']}: "
                            f"{snapshot.get('error', 'no reason given')}"
                        )
                    await asyncio.sleep(5)
        except TimeoutError as exc:
            raise exceptions.BoatTransportError(
                f"Boat snapshot {name} did not become ready"
            ) from exc

    async def delete_snapshot(self, name: str) -> None:
        await self.request("DELETE", f"saved-snapshots/{name}")

    async def find_sandbox(self, name: str) -> str:
        params = {"limit": "100"}
        while True:
            payload = await self.request("GET", "sandboxes", params=params)
            for sandbox in payload["sandboxes"]:
                if sandbox["name"] == name:
                    return sandbox["id"]
            page = payload.get("pageInfo")
            if not page or not page["hasMore"]:
                raise exceptions.BoatNotFoundError(f"Boat sandbox {name!r} was not found")
            params["cursor"] = page["nextCursor"]

    async def delete_sandbox(self, sandbox_id: str) -> None:
        # Boat owns the accepted purge even after it hides the sandbox from lookups.
        await self.request(
            "DELETE",
            f"sandboxes/{sandbox_id}",
            headers={"X-Ascii-Confirm-Delete": sandbox_id},
        )

    async def diagnose(self) -> str:
        await self.request("GET", "sandboxes", params={"limit": "1"})
        return "Boat API authentication and sandbox access succeeded"

    async def aclose(self) -> None:
        await self.client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self.client.request(
                method,
                path,
                json=json,
                params=params,
                headers=headers,
                timeout=timeout or self.settings.api_timeout,
            )
        except httpx.RequestError as exc:
            raise exceptions.BoatTransportError("Boat API transport failed") from exc
        if response.status_code >= 400:
            failure = f"HTTP {response.status_code} {error_code(response)}".rstrip()
            if response.status_code in {401, 403}:
                raise exceptions.BoatAuthError(
                    f"Boat API authentication or authorization failed: {failure}"
                )
            if response.status_code == 404:
                raise exceptions.BoatNotFoundError(f"Boat resource was not found: {failure}")
            if response.status_code >= 500 or response.status_code == 429:
                raise exceptions.BoatTransportError(f"Boat API returned {failure}")
            raise exceptions.BoatCommandError(f"Boat API rejected the request: {failure}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise exceptions.BoatTransportError("Boat API returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise exceptions.BoatTransportError("Boat API returned a non-object response")
        return payload


def error_code(response: httpx.Response) -> str:
    """The code of Boat's error envelope, such as ``plan_required``. Its message
    can echo request data, so only a code reaches an error."""
    with contextlib.suppress(ValueError, KeyError, TypeError):
        code = response.json()["code"]
        if re.fullmatch(r"[a-z0-9_]+", code):
            return code
    return ""
