import unittest
from datetime import datetime, timezone

from svitlo_bot.report_scheduler import due_reports


class ScheduleTests(unittest.TestCase):
    def test_new_year_reports_are_ordered_in_kyiv_time(self):
        start = datetime(2026, 1, 1, 7, 59, tzinfo=timezone.utc)
        end = datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc)
        jobs = list(due_reports(start, end))
        self.assertEqual([kind for kind, _ in jobs], ['day', 'month', 'year'])
        self.assertEqual([when.hour for _, when in jobs], [8, 9, 10])
        self.assertEqual(list(due_reports(end, end)), [])

    def test_summer_schedule_uses_kyiv_offset(self):
        start = datetime(2026, 7, 1, 6, 59, tzinfo=timezone.utc)
        end = datetime(2026, 7, 1, 8, 1, tzinfo=timezone.utc)
        jobs = list(due_reports(start, end))
        self.assertEqual([(kind, when.hour) for kind, when in jobs], [('day', 7), ('month', 8)])

    def test_weekly_report_is_due_monday_at_ten_kyiv(self):
        start = datetime(2026, 3, 30, 6, 59, tzinfo=timezone.utc)
        end = datetime(2026, 3, 30, 7, 1, tzinfo=timezone.utc)
        self.assertEqual([(kind, due.hour) for kind, due in due_reports(start, end)], [('day', 7), ('week', 7)])
