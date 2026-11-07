import asyncio
import json
import unittest
from unittest.mock import patch
from datetime import date
from pathlib import Path

from svitlo_bot.schedules import ScheduleCache, URLS, decode_schedule, schedule_for

FIXTURES = json.loads((Path(__file__).parent.parent / "docs/fixtures/source-examples.json").read_text())


class Response:
    def __init__(self, status, payload=None, headers=None):
        self.status, self.payload, self.headers = status, payload, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        if self.status >= 400:
            raise ValueError("HTTP error")

    async def json(self, **kwargs):
        return self.payload


class Session:
    def __init__(self, responses):
        self.responses, self.calls = iter(responses), []

    def get(self, url, **kwargs):
        self.calls.append(kwargs)
        return next(self.responses)


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    def test_direct_and_wrapped_data_and_unknown_slots(self):
        for key in ("direct", "wrapped"):
            result = schedule_for(decode_schedule(FIXTURES[key]), "example", "1.1", date(2026, 11, 7))
            self.assertEqual([result["slots"][x] for x in ("00:00", "00:30", "01:00")], ["ON", "OFF", "UNKNOWN"])
        tomorrow = schedule_for(decode_schedule(FIXTURES["missing_tomorrow"]), "example", "1.1", date(2026, 11, 8))
        self.assertFalse(tomorrow["available"])

    def test_invalid_response_is_rejected(self):
        for data in ({}, {"body": "{"}, {"regions": [], "date_today": "bad"}):
            with self.assertRaises(ValueError):
                decode_schedule(data)

    def test_malformed_slot_never_becomes_known_power(self):
        data = {'regions': [{'cpu': 'x', 'schedule': {'1': {'2026-11-07': {'00:00': True, '00:30': '2', '01:00': []}}}}]}
        result = schedule_for(data, 'x', '1', date(2026, 11, 7))
        self.assertFalse(result['available'])

    async def test_cache_shared_and_failed_refresh_keeps_timestamp(self):
        session = Session([Response(200, FIXTURES["direct"], {"ETag": "x"}), Response(500)])
        cache = ScheduleCache(session)
        with patch('svitlo_bot.schedules.time') as fake_time:
            clock = fake_time.monotonic
            clock.return_value = 100
            first, second = await asyncio.gather(cache.get(URLS[0]), cache.get(URLS[0]))
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(first, second)
            clock.return_value = 1899
            await cache.get(URLS[0])
            self.assertEqual(len(session.calls), 1)
            clock.return_value = 1900
            stale = await cache.get(URLS[0])
            self.assertEqual(stale[:2], first[:2])
            self.assertTrue(stale[2])
            self.assertEqual(session.calls[1]["headers"]["If-None-Match"], "x")
            clock.return_value = 3699
            self.assertTrue((await cache.get(URLS[0]))[2])
            self.assertEqual(len(session.calls), 2)

    async def test_304_requires_existing_cache(self):
        cache = ScheduleCache(Session([Response(304)]))
        with self.assertRaises(ValueError):
            await cache.get(URLS[0])

    async def test_304_reuses_existing_response(self):
        cache = ScheduleCache(Session([Response(200, FIXTURES["direct"]), Response(304)]), ttl=0)
        first = await cache.get(URLS[0])
        verified = cache.entries[URLS[0]]['verified_at']
        second = await cache.get(URLS[0])
        self.assertEqual(first, second)
        self.assertGreaterEqual(cache.entries[URLS[0]]['verified_at'], verified)
