import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from svitlo_bot import health


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_requires_database_response(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'health'
            pool = AsyncMock()
            task = asyncio.create_task(health.run(pool, str(marker)))
            try:
                for _ in range(20):
                    if marker.exists():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(marker.exists())
                pool.fetchval.assert_awaited_once_with('SELECT 1')
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            marker.touch()
            pool.fetchval.side_effect = OSError('offline')
            task = asyncio.create_task(health.run(pool, str(marker)))
            try:
                for _ in range(20):
                    if not marker.exists():
                        break
                    await asyncio.sleep(0)
                self.assertFalse(marker.exists())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
