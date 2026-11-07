import asyncio
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from svitlo_bot.zabbix_webhook import application, token
from svitlo_bot.zabbix import observe_forever


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_authentication_and_isolation(self):
        secret = 'x' * 32
        first, second = asyncio.Event(), asyncio.Event()
        client = TestClient(TestServer(application(secret, {1: first, 2: second})))
        await client.start_server()
        try:
            response = await client.post('/zabbix/2', headers={'X-Svitlo-Secret': token(secret, 1)})
            self.assertEqual(response.status, 401)
            self.assertFalse(first.is_set() or second.is_set())
            response = await client.post('/zabbix/2', headers={'X-Svitlo-Secret': token(secret, 2)})
            self.assertEqual(response.status, 204)
            self.assertFalse(first.is_set())
            self.assertTrue(second.is_set())
        finally:
            await client.close()

    async def test_signal_does_not_poll_before_interval(self):
        wake = asyncio.Event()
        client = AsyncMock()
        client.sample.return_value = {'state': 'ON'}
        stream = observe_forever(client, '1', 'trigger', '2', '0', '1', interval=.1, wake=wake)
        try:
            await anext(stream)
            wake.set()
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(anext(stream), timeout=.5)
            self.assertGreaterEqual(asyncio.get_running_loop().time() - started, .08)
            self.assertEqual(client.sample.await_count, 2)
        finally:
            await stream.aclose()
