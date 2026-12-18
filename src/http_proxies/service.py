import uuid
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import ResourceNotFoundError
from core.settings import Settings, get_settings
from hosts.exceptions import HostStateError
from hosts.models import HostStatus
from hosts.service import HostService
from http_proxies import exceptions
from providers import exceptions as provider_exceptions
from providers.exe.provider import ExeProvider
from providers.registry import get_vm_provider

ATTACHABLE_HOST_STATUSES = frozenset(
    {
        HostStatus.BOOTSTRAPPING.value,
        HostStatus.ACTIVE.value,
    }
)


class HTTPProxyService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.host_service = HostService(session, settings=self.settings)

    def _exe_provider(self, provider_name: str | None = None) -> ExeProvider:
        try:
            provider = get_vm_provider(provider_name)
        except provider_exceptions.UnknownProviderError as exc:
            raise exceptions.HTTPProxyUnsupportedError(str(exc)) from exc

        if provider.name != ExeProvider.name:
            raise exceptions.HTTPProxyUnsupportedError(
                f"VM provider '{provider.name}' does not support account-bound HTTP proxies"
            )
        return cast(ExeProvider, provider)

    async def create_http_proxy(
        self,
        *,
        name: str,
        target: str,
        headers: dict[str, str],
    ) -> None:
        provider = self._exe_provider()

        try:
            await provider.create_http_proxy(name=name, target=target, headers=headers)
        except provider_exceptions.ProviderHttpProxyExistsError as exc:
            raise exceptions.HTTPProxyExistsError("http proxy already exists") from exc
        except provider_exceptions.ProviderError as exc:
            raise exceptions.HTTPProxyError("http proxy could not be created") from exc

    async def delete_http_proxy(self, name: str) -> None:
        provider = self._exe_provider()

        try:
            await provider.delete_http_proxy(name)
        except provider_exceptions.ProviderHttpProxyNotFoundError as exc:
            raise exceptions.HTTPProxyNotFoundError("http proxy not found") from exc
        except provider_exceptions.ProviderError as exc:
            raise exceptions.HTTPProxyError("http proxy could not be removed") from exc

    async def attach_http_proxy(
        self, name: str, host_id: uuid.UUID, *, service_account: str
    ) -> None:
        host = await self.host_service.get_host_for_update(host_id, service_account=service_account)

        if not host:
            raise ResourceNotFoundError("host not found")

        if host.status not in ATTACHABLE_HOST_STATUSES:
            raise HostStateError("host does not have a backing VM")

        provider = self._exe_provider(host.provider)

        try:
            await provider.attach_http_proxy(name, attach_vm=host.name)
        except provider_exceptions.ProviderTargetVMNotFoundError as exc:
            raise HostStateError("host does not have a backing VM") from exc
        except provider_exceptions.ProviderHttpProxyNotFoundError as exc:
            raise exceptions.HTTPProxyNotFoundError("http proxy not found") from exc
        except provider_exceptions.ProviderError as exc:
            raise exceptions.HTTPProxyError("http proxy could not be attached") from exc

    async def detach_http_proxy(
        self, name: str, host_id: uuid.UUID, *, service_account: str
    ) -> None:
        host = await self.host_service.get_host_for_update(host_id, service_account=service_account)

        if not host:
            raise ResourceNotFoundError("host not found")

        if host.status not in ATTACHABLE_HOST_STATUSES:
            raise HostStateError("host does not have a backing VM")

        provider = self._exe_provider(host.provider)

        try:
            await provider.detach_http_proxy(name, attach_vm=host.name)
        except provider_exceptions.ProviderTargetVMNotFoundError as exc:
            raise HostStateError("host does not have a backing VM") from exc
        except provider_exceptions.ProviderHttpProxyNotFoundError as exc:
            raise exceptions.HTTPProxyNotFoundError("http proxy not found") from exc
        except provider_exceptions.ProviderError as exc:
            raise exceptions.HTTPProxyError("http proxy could not be detached") from exc
