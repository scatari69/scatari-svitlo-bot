import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from svitlo_bot import snmp


class Value:
    def __init__(self, value):
        self.value = value
    def prettyPrint(self):
        return str(self.value)
    def hasValue(self):
        return True
    def __int__(self):
        return int(self.value)


class SnmpTests(unittest.IsolatedAsyncioTestCase):
    async def test_interface_state_and_identity(self):
        engine = SimpleNamespace(close_dispatcher=lambda: None)
        secret = {'version': '2c', 'community': 'test'}
        async def check(admin, oper, actual='uplink', name='eth0'):
            bindings = [(None, Value(actual)), (None, Value(name)), (None, Value(admin)), (None, Value(oper))]
            with patch('svitlo_bot.snmp.SnmpEngine', return_value=engine), patch('svitlo_bot.snmp.transport', AsyncMock(return_value=object())), patch('svitlo_bot.snmp.get_cmd', AsyncMock(return_value=(None, 0, 0, bindings))):
                return (await snmp.sample('router.example', secret, 4, 'uplink', 'eth0', []))['state']
        self.assertEqual(await check(1, 1), 'ON')
        self.assertEqual(await check(1, 2), 'OFF')
        self.assertEqual(await check(2, 2), 'UNKNOWN')
        self.assertEqual(await check(1, 3), 'UNKNOWN')
        self.assertEqual(await check(1, 2, 'different-port'), 'UNKNOWN')
        self.assertEqual(await check(1, 2, name='different-name'), 'UNKNOWN')

    async def test_timeout_becomes_unknown(self):
        with patch('svitlo_bot.snmp.sample', AsyncMock(side_effect=OSError('timeout'))):
            stream = snmp.observe_forever('router.example', {}, 1, 'port', 'eth0', [], interval=0)
            self.assertEqual((await anext(stream))['state'], 'UNKNOWN')
            await stream.aclose()

    async def test_dns_private_requires_exact_permission(self):
        loop = asyncio.get_running_loop()
        records = [(2, 2, 17, '', ('192.168.1.2', 161))]
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=records)):
            with self.assertRaises(ValueError):
                await snmp.resolve_target('router.example', [])
            self.assertEqual(await snmp.resolve_target('router.example', ['router.example']), '192.168.1.2')
        records.append((2, 2, 17, '', ('169.254.169.254', 161)))
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=records)):
            with self.assertRaises(ValueError):
                await snmp.resolve_target('router.example', ['router.example'])

    def test_credentials_and_host_validation(self):
        from pysnmp.proto.rfc1905 import noSuchInstance
        self.assertIsNotNone(snmp.credentials({'version': '3', 'username': 'user', 'auth': '12345678', 'privacy': '12345678'}))
        self.assertIsNotNone(snmp.credentials({'version': '2c', 'community': 'private'}))
        self.assertFalse(snmp.valid_values([(None, noSuchInstance)]))
        for host in ('http://example.com', 'host:161', '../etc', 'user@host'):
            with self.assertRaises(ValueError):
                snmp.normalize_host(host)
