import contextlib
import logging
from datetime import timedelta

from sqlalchemy import select, update

from core.database import async_session_factory
from core.exceptions import ResourceNotFoundError
from core.settings import get_settings
from hosts.service import utc_now
from providers.capabilities import TemplateCapability, resolve_capability
from providers.exceptions import ProviderNotFoundError
from providers.registry import get_vm_provider
from templates.models import Template, TemplateStatus
from templates.service import TemplateService, reapable

logger = logging.getLogger(__name__)


async def reap_templates() -> None:
    settings = get_settings()

    # Builds with no step within the timeout become failed in one guarded
    # UPDATE — the WHERE is the race guard, like the pool claim. This is the
    # only exit for a build whose process died; the failed-retention sweep
    # deletes it later.
    async with async_session_factory() as session:
        result = await session.execute(
            update(Template)
            .where(Template.status == TemplateStatus.BUILDING.value)
            .where(
                Template.updated_at < utc_now() - timedelta(seconds=settings.template_build_timeout)
            )
            .values(
                status=TemplateStatus.FAILED.value,
                last_error=(
                    f"build abandoned: no build step in {settings.template_build_timeout} seconds"
                ),
                updated_at=utc_now(),
            )
            .returning(Template.id)
        )
        abandoned_ids = list(result.scalars())
        await session.commit()
    if abandoned_ids:
        logger.info("template janitor: marked %s abandoned build(s) failed", len(abandoned_ids))

    await delete_abandoned_builders()

    async with async_session_factory() as session:
        candidate_ids = list(
            (await session.execute(select(Template.id).where(reapable(settings)))).scalars()
        )

    for template_id in candidate_ids:
        try:
            async with async_session_factory() as session:
                deleted = await TemplateService(session).delete(template_id, expired_only=True)
        except ResourceNotFoundError:
            continue
        except Exception:
            logger.exception(
                "template janitor: failed to reap template: template_id=%s", template_id
            )
        else:
            if deleted:
                logger.info("template janitor: reaped template: template_id=%s", template_id)


async def delete_abandoned_builders() -> None:
    """A build whose process died leaves its builder at the provider, billed. With
    no build of a provider in flight, every builder it has is one of those."""
    async with async_session_factory() as session:
        providers = list((await session.execute(select(Template.provider).distinct())).scalars())

    for provider in providers:
        try:
            vm = get_vm_provider(provider)
            builders = await resolve_capability(vm, TemplateCapability).find_builders()
            # The builders come first: one that a build makes after this check was
            # not among them.
            async with async_session_factory() as session:
                building = await session.scalar(
                    select(Template.id)
                    .where(Template.provider == provider)
                    .where(Template.status == TemplateStatus.BUILDING.value)
                    .limit(1)
                )
            for builder in [] if building else builders:
                with contextlib.suppress(ProviderNotFoundError):
                    await vm.delete_vm(builder)
                    logger.info(
                        "template janitor: deleted abandoned builder: provider=%s builder=%s",
                        provider,
                        builder,
                    )
        except Exception:
            logger.exception(
                "template janitor: failed to delete abandoned builders: provider=%s", provider
            )
