import unittest
from datetime import date, datetime, time, timedelta, timezone

from svitlo_bot.power_alerts import outage_message, schedule_context
from svitlo_bot.statistics import KYIV


class PowerAlertTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 11, 8)
        self.slots = {f'{hour:02d}:{minute:02d}': 'OFF' if 12 <= hour < 14 else 'ON'
                      for hour in range(24) for minute in (0, 30)}
        self.result = {'available': True, 'emergency': False, 'slots': self.slots}
        self.rows = [{'day': self.day, 'content': {'schedule': self.result}}]

    def instant(self, hour, minute, second=0):
        return datetime.combine(self.day, time(hour, minute, second), KYIV).astimezone(timezone.utc)

    def test_tolerance_and_next_interval(self):
        for instant in (self.instant(11, 45), self.instant(12, 30), self.instant(14, 15)):
            self.assertEqual(schedule_context(self.rows, instant)[0], 'planned')
        for instant in (self.instant(11, 44, 59), self.instant(14, 15, 1)):
            self.assertEqual(schedule_context(self.rows, instant)[0], 'unplanned')
        self.assertEqual(schedule_context(self.rows, self.instant(12, 30))[1], '🟢 14:00–24:00')

    def test_tomorrow_emergency_and_missing_data(self):
        self.slots.update({key: 'OFF' for key in self.slots if key >= '22:00'})
        tomorrow = self.day + timedelta(days=1)
        following = {key: ('OFF' if key < '01:00' else 'ON') for key in self.slots}
        self.rows.append({'day': tomorrow, 'content': {'schedule': {'available': True, 'emergency': False, 'slots': following}}})
        self.assertEqual(schedule_context(self.rows, self.instant(22, 30))[1], '🟢 09.11.2026 01:00–24:00')
        self.result['emergency'] = True
        self.assertEqual(schedule_context(self.rows, self.instant(22, 30)), ('emergency', '🟢 09.11.2026 01:00–24:00'))
        self.assertEqual(schedule_context([], self.instant(22, 30)), ('unknown', None))
        self.result['emergency'] = False
        self.slots['10:00'] = 'UNKNOWN'
        self.assertEqual(schedule_context(self.rows, self.instant(10, 5))[0], 'unknown')

    def test_restoration_tolerance_and_next_outage(self):
        for instant in (self.instant(11, 45), self.instant(13, 45), self.instant(14, 15)):
            self.assertEqual(schedule_context(self.rows, instant, 'ON')[0], 'planned')
        self.assertEqual(schedule_context(self.rows, self.instant(13, 44, 59), 'ON')[0], 'unplanned')
        self.assertEqual(schedule_context(self.rows, self.instant(10, 0), 'ON')[1], '🔴 12:00–14:00')
        self.assertEqual(schedule_context([], self.instant(10, 0), 'ON'), ('unknown', None))
        self.result['emergency'] = True
        self.assertEqual(schedule_context(self.rows, self.instant(10, 0), 'ON'), ('emergency', '🔴 12:00–14:00'))
        text = outage_message(timedelta(minutes=27), True, 'planned', '🔴 12:00–14:00', 'ON')
        self.assertIn('🕑 Світла не було: 27 хв', text)
        self.assertIn('⚠️ Планове включення, відповідає графіку.', text)
        self.assertIn('📅 Наступне вимкнення:\n🔴 12:00–14:00', text)
        self.assertIn('Світла не було щонайменше: 27 хв', outage_message(timedelta(minutes=27), False, 'unknown', None, 'ON'))

    def test_emergency_forecast_is_explicit_and_requires_schedule(self):
        self.result['emergency'] = True
        status, next_on = schedule_context(self.rows, self.instant(12, 30))
        self.assertEqual((status, next_on), ('emergency', '🟢 14:00–24:00'))
        self.assertIn('Орієнтовне ввімкнення за опублікованим графіком', outage_message(None, False, status, next_on))
        self.result['available'] = False
        self.assertEqual(schedule_context(self.rows, self.instant(12, 30)), ('emergency', None))

    def test_message_does_not_claim_unknown_duration(self):
        text = outage_message(timedelta(minutes=27), True, 'planned', '🟢 22:30–24:00')
        self.assertIn('Світло було: 27 хв', text)
        self.assertIn('Планове відключення відповідає графіку', text)
        self.assertIn('🟢 22:30–24:00', text)
        self.assertIn('щонайменше: 27 хв', outage_message(timedelta(minutes=27), False, 'emergency', None))
        for state, label in [('OFF', 'Світло було'), ('ON', 'Світла не було')]:
            text = outage_message(None, False, 'unknown', None, state, timedelta(minutes=27), True)
            self.assertIn(f'{label}: 27 хв', text)
            self.assertNotIn('останньої підтвердженої зміни', text)
        self.assertIn('аварійні відключення', outage_message(None, False, 'emergency', None))


if __name__ == '__main__':
    unittest.main()
