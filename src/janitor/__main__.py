# Cron entry point: `python -m janitor`.
import asyncio

from core.logs import setup_logging
from janitor import reap

setup_logging()
asyncio.run(reap())
