"""Local heartbeat: event loop and PostgreSQL must both respond."""

import asyncio
import logging
import os
import time
from pathlib import Path


async def run(pool, path):
    marker = Path(path)
    marker.unlink(missing_ok=True)
    while True:
        try:
            await asyncio.wait_for(pool.fetchval('SELECT 1'), timeout=5)
            marker.touch()
        except (Exception, asyncio.TimeoutError):
            logging.warning('Перевірка стану бази даних не вдалася')
        await asyncio.sleep(15)


if __name__ == '__main__':
    path = os.environ.get('HEALTHCHECK_PATH', '')
    try:
        healthy = bool(path) and 0 <= time.time() - os.stat(path).st_mtime < 60
    except OSError:
        healthy = False
    raise SystemExit(0 if healthy else 1)
