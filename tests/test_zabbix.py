import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from svitlo_bot.zabbix import ZabbixClient, ZabbixError, observe_forever
from svitlo_bot import zabbix_worker


class ZabbixTests(unittest.IsolatedAsyncioTestCase):
    async def test_trigger_and_manual_closure(self):
        now = str(int(datetime.now(timezone.utc).timestamp()))
        trigger = {'value': '1', 'state': '0', 'status': '0', 'lastchange': now, 'items': [{'state': '0', 'status': '0', 'lastclock': now}]}
        client = ZabbixClient(None, 'https://example.test', 'token')
        client.request = AsyncMock(side_effect=[[{'status': '0'}], [trigger]])
        self.assertEqual((await client.sample('1', 'trigger', '2', '0', '1'))['state'], 'OFF')
        trigger['value'] = '0'
        client.request.side_effect = [[{'status': '0'}], [trigger]]
        self.assertEqual((await client.sample('1', 'trigger', '2', '0', '1'))['state'], 'UNKNOWN')
        trigger['lastchange'] = str(int(now) - 1)
        client.request.side_effect = [[{'status': '0'}], [trigger]]
        self.assertEqual((await client.sample('1', 'trigger', '2', '0', '1'))['state'], 'ON')
        self.assertTrue(all(call.args[0] in ('host.get', 'trigger.get') for call in client.request.await_args_list))

    async def test_item_mapping_stale_and_unknown(self):
        client = ZabbixClient(None, 'https://example.test', 'token')
        row = {'lastvalue': '2', 'state': '0', 'status': '0', 'lastclock': str(int(datetime.now(timezone.utc).timestamp()))}
        client.request = AsyncMock(side_effect=[[{'status': '0'}], [row], [{'status': '0'}], [row], [{'status': '0'}], [row]])
        self.assertEqual((await client.sample('1', 'item', '2', '2', '1'))['state'], 'ON')
        row['lastclock'] = '1'
        self.assertEqual((await client.sample('1', 'item', '2', '2', '1'))['state'], 'UNKNOWN')
        row['lastclock'] = str(int(datetime.now(timezone.utc).timestamp()))
        row['lastvalue'] = '3'
        self.assertEqual((await client.sample('1', 'item', '2', '2', '1'))['state'], 'UNKNOWN')

    async def test_connection_failure_is_unknown(self):
        client = AsyncMock()
        client.sample.side_effect = ZabbixError('offline')
        stream = observe_forever(client, '1', 'trigger', '2', '0', '1', interval=0)
        try:
            result = await asyncio.wait_for(anext(stream), 1)
            self.assertEqual(result['state'], 'UNKNOWN')
        finally:
            await stream.aclose()

    def test_server_origin_must_be_https_without_credentials(self):
        for url in ('http://example.test', 'https://user:password@example.test', 'https://example.test/path'):
            with self.assertRaises(ValueError):
                ZabbixClient(None, url, 'token')

    async def test_worker_writes_observations_with_source_and_expiry(self):
        now = datetime.now(timezone.utc)
        async def events(*args):
            yield {'raw': '1', 'state': 'OFF', 'observed_at': now}
            yield {'raw': '1', 'state': 'OFF', 'observed_at': now + timedelta(seconds=30)}
        save = AsyncMock(return_value=True)
        with patch('svitlo_bot.zabbix_worker.observe_forever', events), patch('svitlo_bot.zabbix_worker.db.record_observation', save):
            await zabbix_worker.run(None, None, 7, 9, 'https://example.test', 'token', '1', 'trigger', '2', '0', '1')
        args = save.await_args.args
        self.assertEqual((args[1], args[2], args[4], args[5], args[6]), (7, 9, 'zabbix', '1', 'OFF'))
        self.assertEqual((args[8] - args[7]).total_seconds(), 120)
