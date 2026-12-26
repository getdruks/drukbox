import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Response, status
from pydantic import AfterValidator, AwareDatetime, Field
from sqlalchemy.exc import SQLAlchemyError

from host_secrets.schemas import (
    SECRET_NAME_PATTERN,
    SecretEntry,
    reject_unknown_secret_services,
)
from hosts import schemas
from hosts.auth import ServiceAccountDep, require_auth
from hosts.deps import get_host_service
from hosts.exceptions import HostTeardownError
from hosts.models import Host
from hosts.service import HostService
from networking.tailscale import NetworkError
from providers import exceptions as provider_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hosts", tags=["hosts"], dependencies=[Depends(require_auth)])

HostServiceDep = Annotated[HostService, Depends(get_host_service)]


@router.post("", response_model=schemas.HostOut, status_code=status.HTTP_201_CREATED)
async def create_host(
    service: HostServiceDep,
    service_account: ServiceAccountDep,
    payload: schemas.HostCreate | None = None,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=255,
            pattern=r"^[A-Za-z0-9_\-:.]+$",
            description=(
                "Caller-supplied retry key. Same key within "
                "IDEMPOTENCY_KEY_TTL_HOURS returns the same host. Charset: "
                "A-Z a-z 0-9 _ - : . (length 1-255)."
            ),
        ),
    ] = None,
) -> Host:
    host_create = payload or schemas.HostCreate()
    permanent = "expires_at" in host_create.model_fields_set and not host_create.expires_at

    try:
        return await service.get_or_create_host(
            service_account=service_account,
            env=host_create.env,
            secrets={name: entry.to_storage() for name, entry in host_create.secrets.items()},
            accepts_secrets=host_create.accepts_secrets,
            image=host_create.image,
            template=host_create.template,
            expires_at=host_create.expires_at,
            permanent=permanent,
            idempotency_key=idempotency_key,
            provider=host_create.provider,
            instance_type=host_create.instance_type,
            disk_gb=host_create.disk_gb,
            cpu=host_create.cpu,
            memory_gb=host_create.memory_gb,
            egress=host_create.egress,
            labels=host_create.labels,
            service=host_create.service.model_dump() if host_create.service else None,
        )
    except (
        provider_exceptions.UnknownProviderError,
        provider_exceptions.UnsupportedSizingError,
        provider_exceptions.CapabilityUnsupportedError,
    ) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        logger.exception("unexpected database error during host provisioning")
        raise HTTPException(
            status_code=503,
            detail="host provisioning could not be completed",
        ) from exc


@router.get("", response_model=list[schemas.HostOut])
async def list_hosts(service: HostServiceDep, service_account: ServiceAccountDep) -> list[Host]:
    return await service.list_hosts(service_account=service_account)


@router.get("/deleted", response_model=list[schemas.DeletedHostOut])
async def list_deleted_hosts(
    service: HostServiceDep,
    service_account: ServiceAccountDep,
    since: AwareDatetime,
    until: AwareDatetime,
) -> list[Host]:
    """The hosts deleted at or after ``since`` and before ``until``, oldest first. A
    deleted host holds no secrets and no env."""
    return await service.list_deleted_hosts(
        service_account=service_account, since=since, until=until
    )


@router.get("/{host_id}", response_model=schemas.HostOut)
async def get_host(
    host_id: uuid.UUID, service: HostServiceDep, service_account: ServiceAccountDep
) -> Host:
    if host := await service.get_host(host_id, service_account=service_account):
        return host
    raise HTTPException(status_code=404, detail="host not found")


@router.get("/{host_id}/service", response_model=schemas.ServiceOut)
async def get_service_of_host(
    host_id: uuid.UUID, service: HostServiceDep, service_account: ServiceAccountDep
) -> schemas.ServiceOut:
    """The service of a host and where its port is published."""
    host = await service.get_host(host_id, service_account=service_account)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    if not host.service:
        raise HTTPException(status_code=404, detail="host has no service")
    return schemas.ServiceOut(**host.service, http_host=host.http_host, http_port=host.http_port)


@router.post("/{host_id}/renew", response_model=schemas.HostOut)
async def renew_host(
    host_id: uuid.UUID,
    service: HostServiceDep,
    service_account: ServiceAccountDep,
    expires_at: Annotated[
        schemas.ExpiresAt,
        Body(
            embed=True,
            description=(
                "Omit or null: extend by LEASE_DEFAULT_TTL from now. "
                "Renewal never makes a host permanent."
            ),
        ),
    ] = None,
) -> Host:
    return await service.renew_host(host_id, service_account=service_account, expires_at=expires_at)


@router.post("/{host_id}/secrets/{service}/refresh", status_code=status.HTTP_204_NO_CONTENT)
async def refresh_secret(
    host_id: uuid.UUID,
    secret: Annotated[str, Path(alias="service", pattern=SECRET_NAME_PATTERN)],
    service: HostServiceDep,
    service_account: ServiceAccountDep,
) -> Response:
    await service.refresh_secret(host_id, secret, service_account=service_account)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{host_id}/secrets", status_code=status.HTTP_201_CREATED)
async def add_secrets(
    host_id: uuid.UUID,
    secrets: Annotated[
        dict[str, SecretEntry],
        Field(min_length=1),
        AfterValidator(reject_unknown_secret_services),
        Body(embed=True),
    ],
    service: HostServiceDep,
    service_account: ServiceAccountDep,
) -> dict[str, str]:
    """The placeholder of each new secret. Drukbox keeps only its fingerprint, so
    this answer is the one time that the caller reads it."""
    return await service.add_secrets(
        host_id,
        {name: entry.to_storage() for name, entry in secrets.items()},
        service_account=service_account,
    )


@router.delete("/{host_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_host(
    host_id: uuid.UUID, service: HostServiceDep, service_account: ServiceAccountDep
) -> Response:
    try:
        await service.delete_host(host_id, service_account=service_account)
    except (provider_exceptions.ProviderError, NetworkError) as exc:
        logger.exception("unexpected error deleting sandbox host")
        raise HostTeardownError("host teardown could not be completed") from exc
    except SQLAlchemyError as exc:
        logger.exception("unexpected database error during host teardown")
        raise HostTeardownError("host teardown could not be completed") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
