import contextlib
import hashlib
import logging
import uuid
from datetime import timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import async_session_factory
from core.exceptions import ResourceNotFoundError
from core.settings import Settings, get_settings
from hosts.service import utc_now
from providers.capabilities import TemplateCapability, resolve_capability
from providers.exceptions import ProviderNotFoundError
from providers.registry import get_vm_provider
from templates.exceptions import TemplateStateError
from templates.models import Template, TemplateStatus

logger = logging.getLogger(__name__)


def reapable(settings: Settings) -> ColumnElement[bool]:
    """Templates the janitor may delete: failed past the retention window,
    or available and unleased past the unused TTL."""
    now = utc_now()
    last_active_at = func.coalesce(Template.last_used_at, Template.created_at)
    return or_(
        and_(
            Template.status == TemplateStatus.FAILED.value,
            Template.updated_at < now - timedelta(seconds=settings.template_failed_retention),
        ),
        and_(
            Template.status == TemplateStatus.AVAILABLE.value,
            last_active_at < now - timedelta(seconds=settings.template_unused_ttl),
        ),
    )


class TemplateService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_or_create(
        self,
        *,
        provider: str | None,
        base_image: str | None,
        setup_script: str,
        label: str,
    ) -> tuple[Template, bool]:
        vm = get_vm_provider(provider)
        resolved_base_image = base_image or vm.default_image
        capability = resolve_capability(vm, TemplateCapability)
        base_image_ref = await capability.refresh_base_image(resolved_base_image)
        setup_script_hash = hashlib.sha256(setup_script.encode("utf-8")).hexdigest()
        now = utc_now()
        template = Template(
            provider=vm.name,
            base_image=resolved_base_image,
            base_image_ref=base_image_ref,
            setup_script_hash=setup_script_hash,
            setup_script=setup_script,
            label=label,
            image="",
            status=TemplateStatus.BUILDING.value,
            last_error="",
            created_at=now,
            updated_at=now,
        )

        async with async_session_factory() as create_session:
            create_session.add(template)
            try:
                await create_session.commit()
            except IntegrityError:
                await create_session.rollback()
            else:
                await create_session.refresh(template)
                return template, True

        winner = (
            await self.session.execute(
                select(Template)
                .where(Template.provider == vm.name)
                .where(Template.base_image == resolved_base_image)
                .where(Template.base_image_ref == base_image_ref)
                .where(Template.setup_script_hash == setup_script_hash)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not winner:
            raise TemplateStateError("template creation race could not be resolved")
        if winner.status == TemplateStatus.FAILED.value:
            # last_error stays readable until the new build ends.
            winner.status = TemplateStatus.BUILDING.value
            winner.build_step = ""
            winner.updated_at = now
            await self.session.commit()
            return winner, True
        return winner, False

    async def claim_unfinished_builds(self) -> list[uuid.UUID]:
        """The templates whose build died with the process that ran it. Each one counts
        as started now, so that the janitor gives it the whole build timeout."""
        result = await self.session.execute(
            update(Template)
            .where(Template.status == TemplateStatus.BUILDING.value)
            .values(build_step="", updated_at=utc_now())
            .returning(Template.id)
        )
        template_ids = list(result.scalars())
        await self.session.commit()
        return template_ids

    async def build(self, template_id: uuid.UUID) -> None:
        async with async_session_factory() as session:
            template = await session.get(Template, template_id)
            if not template:
                raise ResourceNotFoundError("template not found")
            # Release the read transaction before a minutes-long provider build.
            await session.commit()

            async def record_step(step: str) -> None:
                # Setup script output can carry NUL, which a Postgres text column refuses.
                template.build_step = step.replace("\x00", "")
                # The janitor fails a build only once its steps stop coming.
                template.updated_at = utc_now()
                await session.commit()

            try:
                capability = resolve_capability(
                    get_vm_provider(template.provider),
                    TemplateCapability,
                )
                image = await capability.build_template_image(
                    base_image=template.base_image_ref,
                    setup_script=template.setup_script,
                    label=template.label,
                    record_step=record_step,
                )
            except Exception as exc:
                # A step write that failed leaves the session rolled back and the record expired.
                await session.rollback()
                await session.refresh(template)
                logger.exception(
                    "template build failed: template_id=%s provider=%s",
                    template.id,
                    template.provider,
                )
                template.status = TemplateStatus.FAILED.value
                # The error of a failed setup script carries its output, NUL included.
                template.last_error = f"{type(exc).__name__}: {exc}".replace("\x00", "")
            else:
                template.image = image
                template.status = TemplateStatus.AVAILABLE.value
                template.last_error = ""
                template.build_step = ""

            template.updated_at = utc_now()
            await session.commit()

    async def get(self, template_id: uuid.UUID) -> Template | None:
        return await self.session.get(Template, template_id)

    async def list(self) -> list[Template]:
        result = await self.session.execute(select(Template).order_by(Template.created_at.desc()))
        return list(result.scalars())

    async def delete(self, template_id: uuid.UUID, *, expired_only: bool = False) -> bool:
        """Delete the template. Return False when the expired_only guard spares it."""
        result = await self.session.execute(
            select(Template).where(Template.id == template_id).with_for_update()
        )
        template = result.scalar_one_or_none()

        if not template:
            raise ResourceNotFoundError("template not found")

        if expired_only:
            still_reapable = (
                await self.session.execute(
                    select(Template.id)
                    .where(Template.id == template_id)
                    .where(reapable(get_settings()))
                )
            ).scalar_one_or_none()
            # A lease or status change since the janitor selected this row
            # revived it — spare it.
            if not still_reapable:
                return False

        if template.status == TemplateStatus.BUILDING.value:
            raise TemplateStateError("template is still building")

        if template.image:
            capability = resolve_capability(
                get_vm_provider(template.provider),
                TemplateCapability,
            )
            try:
                await capability.delete_template_image(template.image)
            except ProviderNotFoundError:
                logger.warning(
                    "template already absent at provider during teardown: "
                    "template_id=%s image=%s provider=%s",
                    template.id,
                    template.image,
                    template.provider,
                )

        # The janitor visits only the providers that have a template, and this one
        # can be the last.
        await self.delete_abandoned_builders(template.provider)
        await self.session.delete(template)
        await self.session.commit()
        return True

    async def delete_abandoned_builders(self, provider: str) -> None:
        """A build whose process died leaves its builder at the provider, billed. With
        no build of a provider in flight, every builder it has is one of those."""
        vm = get_vm_provider(provider)
        # The builders come first: one that a build makes after the check below
        # is not among them.
        builders = await resolve_capability(vm, TemplateCapability).find_builders()
        building = await self.session.scalar(
            select(Template.id)
            .where(Template.provider == provider)
            .where(Template.status == TemplateStatus.BUILDING.value)
            .limit(1)
        )
        if building:
            return
        for builder in builders:
            with contextlib.suppress(ProviderNotFoundError):
                await vm.delete_vm(builder)
                logger.info("deleted abandoned builder: provider=%s builder=%s", provider, builder)
