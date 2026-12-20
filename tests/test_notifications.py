import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from svitlo_bot.notifications import deliver_one, warning_target_state


class FakeConn:
    def __init__(self, row):
        self.row = row
        self.executed = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, _query, *_args):
        return self.row

    async def execute(self, query, *args):
        self.executed.append((query, args))


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def warning_row(target_state, actual_state):
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(minutes=25)
    return {
        'id': 11,
        'chat_id': 123,
        'event_key': f'schedule:2026-12-20:warning:1:{deadline.isoformat()}:{target_state}:g1',
        'text': 'placeholder',
        'attempts': 0,
        'report_kind': None,
        'report_due': None,
        'image': None,
        'name': 'Дім',
        'schedule_day': now.date(),
        'schedule_revision': 1,
        'schedule_deadline': deadline,
        'address_revision': None,
        'emergency_alert': False,
        'address_allowed': False,
        'schedule_allowed': True,
        'schedule_current': True,
        'schedule_fresh': True,
        'schedule_expired': False,
        'schedule_past': False,
        'allowed': True,
        'actual_allowed': True,
        'owner_allowed': True,
        'actual_state': actual_state,
        'report_since': None,
    }


class NotificationWarningSuppressionTests(unittest.IsolatedAsyncioTestCase):
    def test_warning_target_state_parses_only_valid_warning_keys(self):
        self.assertEqual(warning_target_state('schedule:2026-12-20:warning:1:2026-12-20T12:00:00+00:00:ON:g1'), 'ON')
        self.assertEqual(warning_target_state('schedule:2026-12-20:warning:2:2026-12-20T12:00:00+00:00:OFF:g3'), 'OFF')
        self.assertIsNone(warning_target_state('schedule:2026-12-20:change:2026-12-20:1'))
        self.assertIsNone(warning_target_state('schedule:2026-12-20:warning:1:2026-12-20T12:00:00+00:00:UNKNOWN:g1'))

    async def test_restoration_warning_is_abandoned_when_power_is_already_on(self):
        conn = FakeConn(warning_row('ON', 'ON'))
        bot = AsyncMock()
        self.assertTrue(await deliver_one(FakePool(conn), bot))
        bot.send_message.assert_not_awaited()
        self.assertTrue(any('abandoned=true' in query for query, _ in conn.executed))

    async def test_outage_warning_is_abandoned_when_power_is_already_off(self):
        conn = FakeConn(warning_row('OFF', 'OFF'))
        bot = AsyncMock()
        self.assertTrue(await deliver_one(FakePool(conn), bot))
        bot.send_message.assert_not_awaited()
        self.assertTrue(any('abandoned=true' in query for query, _ in conn.executed))

    async def test_warnings_are_delivered_for_opposite_or_unknown_power_state(self):
        for target_state, actual_state in (('ON', 'OFF'), ('OFF', 'ON'), ('ON', None), ('OFF', None)):
            conn = FakeConn(warning_row(target_state, actual_state))
            bot = AsyncMock()
            self.assertTrue(await deliver_one(FakePool(conn), bot))
            bot.send_message.assert_awaited_once()
            self.assertTrue(any('delivered=true' in query for query, _ in conn.executed))
