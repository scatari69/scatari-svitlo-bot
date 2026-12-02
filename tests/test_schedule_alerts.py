import unittest
from datetime import date, datetime, timezone

from svitlo_bot.schedule_alerts import format_schedule_update, important_change, local_time, transitions, warning_message
from svitlo_bot.schedules import schedule_for


class ScheduleAlertTests(unittest.TestCase):
    def test_warning_uses_remaining_minutes_and_ukrainian_grammar(self):
        from datetime import timedelta
        now = datetime(2026, 11, 8, 12, tzinfo=timezone.utc)
        self.assertIn('🔌 Через 30 хвилин відключення електроенергії за графіком.', warning_message('Дім', 'OFF', now + timedelta(minutes=30), now))
        self.assertIn('🔌 Через 2 хвилини відновлення електропостачання за графіком.', warning_message('Дім', 'ON', now + timedelta(seconds=61), now))
        self.assertIn('Через 1 хвилину', warning_message('Дім', 'ON', now + timedelta(seconds=20), now))

    def test_update_includes_both_days_and_unknown_without_guessing(self):
        today = date(2026, 11, 7)
        tomorrow = date(2026, 11, 8)
        slots = {f'{h:02d}:{m:02d}': ('OFF' if h < 2 else 'ON' if h < 23 else 'UNKNOWN') for h in range(24) for m in (0, 30)}
        tomorrow_slots = {key: 'ON' for key in slots}
        current = {'available': True, 'emergency': False, 'slots': slots}
        following = {'available': True, 'emergency': False, 'slots': tomorrow_slots}
        text = format_schedule_update('Дім', today, {today: current, tomorrow: following})
        self.assertIn('СЬОГОДНІ (07.11.2026)\n❌ Без світла 2 год\n💡 Зі світлом 21 год\n⚪ Немає даних 1 год', text)
        self.assertIn('🔴 00:00 ━ 02:00 (2 год)', text)
        self.assertIn('⚪ 23:00 ━ 00:00 (1 год) — немає даних', text)
        self.assertIn('ЗАВТРА (08.11.2026)\n❌ Без світла 0 хв\n💡 Зі світлом 24 год', text)
        self.assertIn('💡 Зі світлом 24 год\n\n🟢', text)
        self.assertIn('🟢 00:00 ━ 00:00 (24 год)', text)
        for emergency in (False, True):
            text = format_schedule_update('Дім', today, {today: current, tomorrow: {'available': False, 'emergency': emergency}})
            self.assertNotIn('ЗАВТРА', text)

    def test_emergency_and_dst_are_explained(self):
        day = date(2026, 10, 25)
        slots = {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}
        text = format_schedule_update('Дім', day, {day: {'available': True, 'emergency': False, 'slots': slots}})
        self.assertIn('Перехід часу', text)
        text = format_schedule_update('Дім', day, {day: {'available': True, 'emergency': True, 'slots': slots}})
        self.assertIn('Аварійні відключення', text)
        self.assertIn('Зі світлом 24 год', text)
        self.assertIn('🟢 00:00 ━ 00:00 (24 год)', text)
        self.assertIn('опублікований графік може не діяти', text)
        from datetime import timedelta
        both = {day: {'available': True, 'emergency': True, 'slots': slots},
                day + timedelta(days=1): {'available': True, 'emergency': True, 'slots': slots}}
        self.assertIn('ЗАВТРА', format_schedule_update('Дім', day, both))
        missing = format_schedule_update('Дім', day, {day: {'available': False, 'emergency': True}})
        self.assertIn('Аварійні відключення', missing)
        self.assertIn('Графік не опубліковано', missing)

    def test_longest_alternating_schedule_fits_one_telegram_message(self):
        from datetime import timedelta
        day = date(2026, 11, 7)
        slots = {f'{h:02d}:{m:02d}': ('UNKNOWN' if m == 0 else 'OFF') for h in range(24) for m in (0, 30)}
        result = {'available': True, 'emergency': False, 'slots': slots}
        for emergency in (False, True):
            result['emergency'] = emergency
            self.assertLessEqual(len(format_schedule_update('x' * 100, day, {day: result, day + timedelta(days=1): result})), 4096)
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

    def test_past_slot_changes_are_not_ignored(self):
        old = {'available': True, 'emergency': False, 'slots': {'10:00': 'ON', '13:00': 'ON'}}
        new = {'available': True, 'emergency': False, 'slots': {'10:00': 'OFF', '13:00': 'ON'}}
        self.assertTrue(important_change(old, new))
        new['slots']['13:00'] = 'OFF'
        self.assertTrue(important_change(old, new))

    def test_emergency_flag_alone_is_not_a_schedule_change(self):
        old = {'available': True, 'emergency': False, 'slots': {'00:00': 'ON'}}
        self.assertFalse(important_change(old, {**old, 'emergency': True}))
