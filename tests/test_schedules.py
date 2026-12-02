import asyncio
import json
import unittest
from unittest.mock import patch
from datetime import date
from pathlib import Path

from svitlo_bot.schedules import ScheduleCache, URLS, decode_alerts, decode_areas, decode_schedule, schedule_for, schedule_url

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
        self.responses, self.calls, self.urls = iter(responses), [], []

    def get(self, url, **kwargs):
        self.calls.append(kwargs)
        self.urls.append(url)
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

    def test_region_aliases_keep_saved_settings_and_prefer_exact_match(self):
        day = date(2026, 11, 7)
        data = {'regions': [{'cpu': 'kharkivska-oblast', 'schedule': {'18.1': {day.isoformat(): {'00:00': 2}}}},
                            {'cpu': 'harkivska-oblast', 'schedule': {'18.1': {day.isoformat(): {'00:00': 1}}}}]}
        self.assertEqual(schedule_for(data, 'harkivska-oblast', '18.1', day)['slots']['00:00'], 'ON')
        data['regions'].pop()
        self.assertEqual(schedule_for(data, 'harkivska-oblast', '18.1', day)['slots']['00:00'], 'OFF')
        self.assertFalse(schedule_for(data, 'harkivska-oblast', '18.2', day)['available'])
        self.assertIsNone(schedule_for(data, 'other', '18.1', day))

    def test_malformed_slot_never_becomes_known_power(self):
        data = {'regions': [{'cpu': 'x', 'schedule': {'1': {'2026-11-07': {'00:00': True, '00:30': '2', '01:00': []}}}}]}
        result = schedule_for(data, 'x', '1', date(2026, 11, 7))
        self.assertFalse(result['available'])
        self.assertFalse(result['emergency_known'])
        data['regions'][0]['emergency'] = False
        self.assertTrue(schedule_for(data, 'x', '1', date(2026, 11, 7))['emergency_known'])
        data['regions'][0].pop('emergency')
        data['regions'][0]['emergency_days'] = {}
        self.assertTrue(schedule_for(data, 'x', '1', date(2026, 11, 7))['emergency_known'])
        self.assertFalse(schedule_for(data, 'x', 'missing', date(2026, 11, 7))['emergency_known'])

    def test_alerts_energy_dates_status_and_half_hours(self):
        row = {'initiator': 'operator', 'queue': '1.1', 'today_date': '2026-11-07',
               'tomorrow_date': '2026-11-08', 'today_status': 'ScheduleApplies',
               'tomorrow_status': 'EmergencyShutdowns', 'today': [0, 1, 2, 3] + [0] * 20,
               'tomorrow': [], 'today_possible': [0, 0, 0, 0, 2] + [0] * 19}
        data = decode_alerts([row], 'kyiv')
        result = schedule_for(data, 'kyiv:operator', '1.1', date(2026, 11, 7))
        self.assertEqual([result['slots'][f'{h:02d}:{m:02d}'] for h in range(5) for m in (0, 30)],
                         ['ON', 'ON', 'OFF', 'OFF', 'OFF', 'ON', 'ON', 'OFF', 'UNKNOWN', 'ON'])
        tomorrow = schedule_for(data, 'kyiv:operator', '1.1', date(2026, 11, 8))
        self.assertTrue(tomorrow['emergency'])
        self.assertFalse(tomorrow['available'])
        with self.assertRaises(ValueError):
            decode_alerts([dict(row, today=[True] * 24)], 'kyiv')
        with self.assertRaises(ValueError):
            decode_alerts([row, row], 'kyiv')

    def test_emergency_published_schedule_requires_matching_date_and_valid_hours(self):
        row = {'initiator': 'op', 'queue': '1', 'today_date': '2026-11-07',
               'tomorrow_date': '2026-11-08', 'today_status': 'EmergencyShutdowns',
               'tomorrow_status': 'WaitingForSchedule', 'today': [], 'tomorrow': [],
               'today_published_schedule': {'date_slug': '2026-11-07', 'status': 'ScheduleApplies',
                                            'hours': [1, 2, 3] + [0] * 21, 'possible': [0] * 24}}
        result = schedule_for(decode_alerts([row], 'kyiv'), 'kyiv:op', '1', date(2026, 11, 7))
        self.assertTrue(result['emergency'])
        self.assertTrue(result['available'])
        self.assertEqual([result['slots'][t] for t in ('00:00', '01:00', '01:30', '02:00', '02:30')],
                         ['OFF', 'OFF', 'ON', 'ON', 'OFF'])
        row['today_published_schedule']['date_slug'] = '2026-11-06'
        self.assertFalse(schedule_for(decode_alerts([row], 'kyiv'), 'kyiv:op', '1', date(2026, 11, 7))['available'])
        row['today_published_schedule']['date_slug'] = '2026-11-07'
        row['today_published_schedule']['hours'][0] = True
        self.assertFalse(schedule_for(decode_alerts([row], 'kyiv'), 'kyiv:op', '1', date(2026, 11, 7))['available'])

    async def test_alerts_cache_uses_key_and_area(self):
        row = {'initiator': 'op', 'queue': '1', 'today_date': '2026-11-07',
               'tomorrow_date': '2026-11-08', 'today_status': 'WaitingForSchedule',
               'tomorrow_status': 'WaitingForSchedule', 'today': [], 'tomorrow': []}
        session = Session([Response(200, [row])])
        with patch.dict('os.environ', {'ALERTS_ENERGY_API_KEY': 'test-key'}):
            cache = ScheduleCache(session)
            first = await cache.get(schedule_url(3, 'kyiv:op'))
            await cache.get(schedule_url(3, 'kyiv:op'))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0]['headers']['Authorization'], 'Bearer test-key')
        self.assertEqual(session.urls[0], URLS[2] + 'kyiv/shutdowns')
        self.assertEqual(first[0]['regions'][0]['cpu'], 'kyiv:op')

    async def test_alerts_areas_refresh_independently(self):
        row = {'initiator': 'op', 'queue': '1', 'today_date': '2026-11-07',
               'tomorrow_date': '2026-11-08', 'today_status': 'WaitingForSchedule',
               'tomorrow_status': 'WaitingForSchedule', 'today': [], 'tomorrow': []}
        session = Session([Response(200, [{'slug': 'kyiv', 'name': 'Київ'}]),
                           Response(200, [row]), Response(200, [row])])
        with patch.dict('os.environ', {'ALERTS_ENERGY_API_KEY': 'test-key'}), \
             patch('svitlo_bot.schedules.time') as clock:
            clock.monotonic.return_value = 100
            cache = ScheduleCache(session)
            areas = await cache.get(URLS[2] + 'overview')
            kyiv, lviv = await asyncio.gather(cache.get(schedule_url(3, 'kyiv:op')),
                                               cache.get(schedule_url(3, 'lviv:op')))
            await cache.get(schedule_url(3, 'kyiv:op'))
            self.assertEqual(areas[0]['regions'][0]['cpu'], 'kyiv')
            self.assertEqual(kyiv[0]['regions'][0]['cpu'], 'kyiv:op')
            self.assertEqual(lviv[0]['regions'][0]['cpu'], 'lviv:op')
            self.assertEqual(len(session.calls), 3)
        with self.assertRaises(ValueError):
            schedule_url(3, '../other')
        with self.assertRaises(ValueError):
            decode_areas([{'slug': '../bad', 'name': 'x'}])

    async def test_retry_after_is_respected(self):
        session = Session([Response(429, headers={'Retry-After': '3600'})])
        cache = ScheduleCache(session)
        with patch.dict('os.environ', {'ALERTS_ENERGY_API_KEY': 'test-key'}), \
             patch('svitlo_bot.schedules.time') as clock:
            clock.monotonic.return_value = 100
            with self.assertRaises(ValueError):
                await cache.get(schedule_url(3, 'kyiv:op'))
            clock.monotonic.return_value = 2000
            with self.assertRaises(ValueError):
                await cache.get(schedule_url(3, 'kyiv:op'))
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(cache.retry_after[schedule_url(3, 'kyiv:op')], 3700)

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
