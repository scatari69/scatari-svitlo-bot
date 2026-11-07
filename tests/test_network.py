import socket
import unittest
from unittest.mock import AsyncMock

from svitlo_bot.network import SafeResolver, normalize_origin, validate_origin


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def test_origin_validation(self):
        self.assertEqual(normalize_origin('https://ExAmPlE.com:443/'), 'https://example.com')
        for url in ('http://example.com', 'https://user:pass@example.com', 'https://example.com/api',
                    'https://127.0.0.1', 'https://169.254.169.254', 'https://[::1]', 'https://10.0.0.1'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_origin(url)
        self.assertEqual(validate_origin('https://10.0.0.1', ['https://10.0.0.1']), 'https://10.0.0.1')
        with self.assertRaises(ValueError):
            validate_origin('https://127.0.0.1', ['https://127.0.0.1'])
        with self.assertRaises(ValueError):
            validate_origin('https://[::ffff:127.0.0.1]')

    async def test_dns_rebinding_and_mixed_answers_are_blocked(self):
        base = AsyncMock()
        base.resolve.side_effect = [[{'host': '8.8.8.8'}], [{'host': '127.0.0.1'}],
                                    [{'host': '8.8.8.8'}, {'host': '192.168.1.3'}]]
        resolver = SafeResolver(resolver=base)
        self.assertEqual((await resolver.resolve('example.com', 443, socket.AF_INET))[0]['host'], '8.8.8.8')
        for _ in range(2):
            with self.assertRaises(OSError):
                await resolver.resolve('example.com', 443, socket.AF_INET)

    async def test_private_exemption_is_per_origin_and_port(self):
        base = AsyncMock()
        base.resolve.return_value = [{'host': '192.168.1.5'}]
        resolver = SafeResolver(['https://example.com:8443'], resolver=base)
        self.assertTrue(await resolver.resolve('example.com', 8443))
        with self.assertRaises(OSError):
            await resolver.resolve('example.com', 443)
        with self.assertRaises(OSError):
            await resolver.resolve('other.example', 8443)
        base.resolve.return_value = [{'host': '169.254.169.254'}]
        with self.assertRaises(OSError):
            await resolver.resolve('example.com', 8443)
