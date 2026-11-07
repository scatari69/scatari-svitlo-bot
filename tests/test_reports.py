import unittest
from datetime import datetime, timedelta, timezone

from svitlo_bot import reports
from svitlo_bot.statistics import Interval, calculate


class ReportTests(unittest.TestCase):
    def test_selected_past_and_current_periods(self):
        now = datetime(2026, 11, 7, 10, tzinfo=timezone.utc)
        start, end, bounds, _ = reports.selected_period('day', '25.10.2026', now)
        self.assertEqual(end - start, timedelta(hours=25))
        self.assertEqual(len(bounds) - 1, 25)
        self.assertEqual(reports.selected_period('month', '11.2026', now)[1], now)
        self.assertEqual(reports.selected_period('year', '2024', now)[1] - reports.selected_period('year', '2024', now)[0], timedelta(days=366))
        for kind, value in [('day', '31.02.2026'), ('day', '08.11.2026'), ('month', '12.2026'), ('year', '2027'), ('day', '1.01.2026')]:
            with self.assertRaises(ValueError):
                reports.selected_period(kind, value, now)

    def test_dst_days_have_correct_hour_buckets(self):
        for now, expected in ((datetime(2026, 3, 30, 12, tzinfo=timezone.utc), 23),
                              (datetime(2026, 10, 26, 12, tzinfo=timezone.utc), 25)):
            start, end, bounds, labels = reports.period('day', now, previous=True)
            self.assertEqual(end - start, timedelta(hours=expected))
            self.assertEqual(len(labels), expected)
            self.assertEqual(len(set(labels)), expected)
            self.assertEqual(sum((calculate([], a, b).unknown for a, b in zip(bounds, bounds[1:])), timedelta()), end - start)

    def test_calendar_boundaries_and_partial_period(self):
        now = datetime(2024, 3, 5, 11, 30, tzinfo=timezone.utc)
        start, end, bounds, labels = reports.period('month', now, previous=True)
        self.assertEqual(len(labels), 29)
        self.assertEqual((end - start).days, 29)
        start, end, _, _ = reports.period('year', now)
        self.assertEqual(end, now)
        self.assertEqual(start.year, 2023)  # Kyiv midnight on January 1 is in UTC on December 31.
        self.assertTrue(bounds)

    def test_png_and_summary_with_partial_data(self):
        now = datetime(2026, 2, 2, 12, tzinfo=timezone.utc)
        start, end, boundaries, labels = reports.period('day', now, previous=True)
        intervals = [Interval(start, start + timedelta(hours=3), 'ON'), Interval(start + timedelta(hours=3), start + timedelta(hours=5), 'OFF')]
        total = calculate(intervals, start, end)
        per_bucket = [calculate(intervals, a, b) for a, b in zip(boundaries, boundaries[1:])]
        self.assertEqual(sum((v.on for v in per_bucket), timedelta()), total.on)
        self.assertEqual(sum((v.off for v in per_bucket), timedelta()), total.off)
        self.assertEqual(sum((v.unknown for v in per_bucket), timedelta()), total.unknown)
        self.assertTrue(reports.chart(intervals, boundaries, labels).startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertIn('Немає даних', reports.summary('Дім', 'day', start, end, total))

    def test_ongoing_at_period_end_and_generation_time(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(hours=2)
        active = [Interval(start, end + timedelta(minutes=1), 'OFF')]
        text = reports.summary('Дім', 'day', start, end, calculate(active, start, end), active, end)
        self.assertIn('На кінець періоду відключення тривало', text)
        self.assertIn('Сформовано: 01.01.2026 04:00:00 +0200', text)
        ended = [Interval(start, end - timedelta(minutes=1), 'OFF')]
        self.assertNotIn('відключення тривало', reports.summary('Дім', 'day', start, end, calculate(ended, start, end), ended))
