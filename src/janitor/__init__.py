from hosts.janitor import purge_deleted_hosts, reap_expired_hosts
from templates.janitor import reap_templates


async def reap() -> None:
    await reap_expired_hosts()
    await purge_deleted_hosts()
    await reap_templates()
