from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Response, status
from pydantic import Field
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_session
from core.exceptions import ResourceNotFoundError
from hosts.auth import require_admin_auth
from hosts.models import Host
from hosts.service import utc_now
from service_accounts.exceptions import ServiceAccountExistsError, ServiceAccountStateError
from service_accounts.models import ServiceAccount

SERVICE_ACCOUNT_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"

router = APIRouter(
    prefix="/service-accounts",
    tags=["service-accounts"],
    dependencies=[Depends(require_admin_auth)],
)

ServiceAccountName = Annotated[str, Path(pattern=SERVICE_ACCOUNT_NAME_PATTERN)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
HostLimits = dict[str, Annotated[int, Field(ge=0)]]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_service_account(
    name: Annotated[str, Body(embed=True, pattern=SERVICE_ACCOUNT_NAME_PATTERN)],
    host_limits: Annotated[HostLimits, Body(default_factory=dict)],
    session: SessionDep,
    response: Response,
) -> dict[str, str | HostLimits]:
    account = ServiceAccount(name=name, host_limits=host_limits)
    token = account.issue_token()
    session.add(account)

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ServiceAccountExistsError(f"service account {name} already exists") from exc

    response.headers["Cache-Control"] = "no-store"
    return {"name": name, "token": token, "host_limits": host_limits}


@router.patch("/{name}")
async def update_service_account(
    name: ServiceAccountName,
    host_limits: Annotated[HostLimits, Body(embed=True)],
    session: SessionDep,
) -> dict[str, str | HostLimits]:
    if account := await session.get(ServiceAccount, name):
        if account.name == ServiceAccount.ADMIN:
            raise ServiceAccountStateError("the admin account has no host limits")
        account.host_limits = host_limits
        await session.commit()
        return {"name": name, "host_limits": account.host_limits}
    raise ResourceNotFoundError("service account not found")


@router.post("/{name}/rotate-token")
async def rotate_token(
    name: ServiceAccountName, session: SessionDep, response: Response
) -> dict[str, str]:
    if account := await session.get(ServiceAccount, name):
        if account.name == ServiceAccount.ADMIN:
            raise ServiceAccountStateError("the admin account has no token to rotate")
        token = account.issue_token()
        await session.commit()
        response.headers["Cache-Control"] = "no-store"
        return {"name": name, "token": token}
    raise ResourceNotFoundError("service account not found")


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_service_account(name: ServiceAccountName, session: SessionDep) -> Response:
    if account := await session.get(ServiceAccount, name):
        if account.name == ServiceAccount.ADMIN:
            raise ServiceAccountStateError("the admin account has no token to revoke")
        # A later account of the same name must not find hosts waiting for it.
        await session.execute(
            update(Host)
            .where(Host.service_account == name)
            .values(service_account=ServiceAccount.ADMIN, updated_at=utc_now())
        )
        await session.delete(account)
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    raise ResourceNotFoundError("service account not found")
