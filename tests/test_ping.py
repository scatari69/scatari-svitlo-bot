import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from svitlo_bot import ping, ping_worker


class PingTests(unittest.IsolatedAsyncioTestCase):
    def test_host_validation_rejects_unsafe_and_option_like_inputs(self):
        self.assertEqual(ping.normalize_host(' 8.8.8.8 '), '8.8.8.8')
        self.assertEqual(ping.normalize_host('[2001:4860:4860::8888]'), '2001:4860:4860::8888')
        self.assertEqual(ping.normalize_host('Router.Example.'), 'router.example')
        for bad in ('', '-c', '-W1', 'http://example.com', 'host:80', '../etc', 'user@host', 'a b', '-bad.example', 'bad-.example'):
            with self.assertRaises(ValueError):
                ping.normalize_host(bad)

    async def test_dns_private_requires_exact_permission_and_prefers_ipv4(self):
        loop = asyncio.get_running_loop()
        records = [(2, 2, 17, '', ('192.168.1.2', 0))]
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=records)):
            with self.assertRaises(ValueError):
                await ping.resolve_target('router.example', [])
            self.assertEqual(await ping.resolve_target('router.example', ['router.example']), '192.168.1.2')
        mixed = [(2, 2, 17, '', ('192.168.1.2', 0)), (2, 2, 17, '', ('169.254.169.254', 0))]
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=mixed)):
            with self.assertRaises(ValueError):
                await ping.resolve_target('router.example', ['router.example'])
        dual = [(10, 2, 17, '', ('2001:4860:4860::8888', 0, 0, 0)), (2, 2, 17, '', ('8.8.8.8', 0))]
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=dual)):
            self.assertEqual(await ping.resolve_target('dns.google', []), '8.8.8.8')

    def test_ping_command_builds_safe_platform_args(self):
        self.assertEqual(ping.ping_command('8.8.8.8', timeout=2, platform='linux'),
                         ['ping', '-4', '-n', '-c', '1', '-W', '2', '--', '8.8.8.8'])
        self.assertEqual(ping.ping_command('2001:4860:4860::8888', timeout=3, platform='linux'),
                         ['ping', '-6', '-n', '-c', '1', '-W', '3', '--', '2001:4860:4860::8888'])
        self.assertEqual(ping.ping_command('8.8.8.8', timeout=2, platform='win32'),
                         ['ping', '-4', '-n', '1', '-w', '2000', '8.8.8.8'])
        with self.assertRaises(ValueError):
            ping.ping_command('router.example')

    async def test_sample_retries_single_loss_and_maps_timeout_to_off(self):
        with patch('svitlo_bot.ping.resolve_target', AsyncMock(return_value='8.8.8.8')), \
             patch('svitlo_bot.ping.ping_address', AsyncMock(side_effect=[True])) as probe:
            result = await ping.sample('dns.google', [])
            self.assertEqual(result['state'], 'ON')
            self.assertEqual(result['raw'], '8.8.8.8:up')
            self.assertEqual(probe.await_count, 1)

        with patch('svitlo_bot.ping.resolve_target', AsyncMock(return_value='8.8.8.8')), \
             patch('svitlo_bot.ping.ping_address', AsyncMock(side_effect=[False, True])) as probe:
            result = await ping.sample('dns.google', [])
            self.assertEqual(result['state'], 'ON')
            self.assertEqual(probe.await_count, 2)

        with patch('svitlo_bot.ping.resolve_target', AsyncMock(return_value='8.8.8.8')), \
             patch('svitlo_bot.ping.ping_address', AsyncMock(side_effect=[False, False])) as probe:
            result = await ping.sample('dns.google', [])
            self.assertEqual(result['state'], 'OFF')
            self.assertEqual(result['raw'], '8.8.8.8:down')
            self.assertEqual(probe.await_count, 2)

    async def test_ping_tool_and_dns_errors_become_unknown(self):
        proc = SimpleNamespace(returncode=2, wait=AsyncMock(return_value=2), kill=lambda: None)
        with patch('svitlo_bot.ping.asyncio.create_subprocess_exec', AsyncMock(return_value=proc)):
            with self.assertRaises(OSError):
                await ping.ping_address('8.8.8.8')

        with patch('svitlo_bot.ping.sample', AsyncMock(side_effect=OSError('dns error'))):
            stream = ping.observe_forever('router.example', [], interval=0)
            self.assertEqual((await anext(stream))['state'], 'UNKNOWN')
            await stream.aclose()

    async def test_ping_worker_confirms_transitions_and_keeps_first_timestamp(self):
        start = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        events = [
            {'raw': '8.8.8.8:up', 'state': 'ON', 'observed_at': start},
            {'raw': '8.8.8.8:up', 'state': 'ON', 'observed_at': start + timedelta(seconds=30)},
            {'raw': '8.8.8.8:down', 'state': 'OFF', 'observed_at': start + timedelta(seconds=60)},
            {'raw': '8.8.8.8:up', 'state': 'ON', 'observed_at': start + timedelta(seconds=90)},
            {'raw': '8.8.8.8:down', 'state': 'OFF', 'observed_at': start + timedelta(seconds=120)},
            {'raw': '8.8.8.8:down', 'state': 'OFF', 'observed_at': start + timedelta(seconds=150)},
            {'raw': '', 'state': 'UNKNOWN', 'observed_at': start + timedelta(seconds=180)},
        ]

        async def fake_stream(*_args):
            for event in events:
                yield event

        recorded = []

        async def fake_record(_pool, owner_id, location_id, _key, source, raw, state, observed_at, valid_until):
            recorded.append((owner_id, location_id, source, raw, state, observed_at, valid_until))
            return True

        with patch('svitlo_bot.ping_worker.observe_forever', fake_stream), \
             patch('svitlo_bot.ping_worker.db.record_observation', fake_record):
            await ping_worker.run(object(), 42, 7, '8.8.8.8', [], interval=30)

        self.assertEqual([(item[2], item[4], item[5]) for item in recorded], [
            ('ping', 'ON', start),
            ('ping', 'ON', start + timedelta(seconds=90)),
            ('ping', 'OFF', start + timedelta(seconds=120)),
            ('ping', 'UNKNOWN', start + timedelta(seconds=180)),
        ])
