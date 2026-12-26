from unittest.mock import AsyncMock

import janitor


async def test_reap_runs_every_reaper(monkeypatch):
    """One cron entry sweeps expired hosts, deleted host records, and templates."""
    hosts_reaper = AsyncMock()
    deleted_hosts_purge = AsyncMock()
    templates_reaper = AsyncMock()
    monkeypatch.setattr(janitor, "reap_expired_hosts", hosts_reaper)
    monkeypatch.setattr(janitor, "purge_deleted_hosts", deleted_hosts_purge)
    monkeypatch.setattr(janitor, "reap_templates", templates_reaper)

    await janitor.reap()

    hosts_reaper.assert_awaited_once_with()
    deleted_hosts_purge.assert_awaited_once_with()
    templates_reaper.assert_awaited_once_with()
