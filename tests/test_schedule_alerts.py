import unittest
from datetime import date, datetime, timezone

from svitlo_bot.schedule_alerts import important_change, local_time, transitions
from svitlo_bot.schedules import schedule_for


class ScheduleAlertTests(unittest.TestCase):
    def test_transitions_require_known_previous_state(self):
        source = {'regions': [{'cpu': 'x', 'schedule': {'1': {'2026-11-07': {'00:00': 2, '00:30': 2, '01:00': 1, '01:30': 0, '02:00': 2}}}}]}
        day = date(2026, 11, 7)
        result = schedule_for(source, 'x', '1', day)
        changes = transitions(day, result, 'ON')
        self.assertEqual([state for _, state in changes], ['OFF', 'ON'])
        self.assertEqual(len(transitions(day, result, 'UNKNOWN')), 1)
        result['emergency'] = True
        self.assertEqual(transitions(day, result, 'ON'), [])

    def test_dst_ambiguous_and_missing_times_are_not_scheduled(self):
        self.assertIsNone(local_time(date(2026, 3, 29), '03:00'))
        self.assertIsNone(local_time(date(2026, 10, 25), '03:00'))
        self.assertIsNotNone(local_time(date(2026, 10, 25), '04:00'))

    def test_past_only_changes_do_not_notify(self):
        now = datetime(2026, 11, 7, 10, tzinfo=timezone.utc)
        old = {'available': True, 'emergency': False, 'slots': {'10:00': 'ON', '13:00': 'ON'}}
        new = {'available': True, 'emergency': False, 'slots': {'10:00': 'OFF', '13:00': 'ON'}}
        self.assertFalse(important_change(old, new, date(2026, 11, 7), now))
        new['slots']['13:00'] = 'OFF'
        self.assertTrue(important_change(old, new, date(2026, 11, 7), now))
