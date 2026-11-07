import unittest
from datetime import date, datetime, timedelta, timezone

from svitlo_bot.statistics import Interval, calculate, day_bounds

UTC = timezone.utc


def at(hour):
    return datetime(2026, 1, 2, hour, tzinfo=UTC)


class StatisticsTests(unittest.TestCase):
    def test_gaps_boundaries_and_outage_count(self):
        values = [Interval(at(0), at(3), "ON"), Interval(at(3), at(5), "OFF"),
                  Interval(at(6), at(7), "OFF"), Interval(at(7), None, "ON")]
        result = calculate(values, at(2), at(8))
        self.assertEqual((result.on, result.off, result.unknown),
                         (timedelta(hours=2), timedelta(hours=3), timedelta(hours=1)))
        self.assertEqual(result.outages, 1)
        self.assertEqual(result.longest_outage, timedelta(hours=2))
        self.assertAlmostEqual(result.coverage, 5 / 6)
        self.assertAlmostEqual(result.on_share, 2 / 5)

    def test_start_boundary_and_clipped_outage(self):
        values = [Interval(at(0), at(2), "ON"), Interval(at(2), at(5), "OFF")]
        self.assertEqual(calculate(values, at(2), at(4)).outages, 1)
        self.assertEqual(calculate(values, at(3), at(4)).outages, 0)
        self.assertEqual(calculate(values, at(3), at(4)).longest_outage, timedelta(hours=1))

    def test_unknown_only_and_empty(self):
        result = calculate([], at(0), at(4))
        self.assertEqual(result.unknown, timedelta(hours=4))
        self.assertEqual(result.coverage, 0)
        self.assertIsNone(result.on_share)
        self.assertEqual(calculate([], at(0), at(0)).unknown, timedelta())

    def test_kyiv_dst_days_and_leap_day(self):
        for day, hours in [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25), (date(2024, 2, 29), 24)]:
            start, end = day_bounds(day)
            result = calculate([], start, end)
            self.assertEqual(result.unknown, timedelta(hours=hours))

    def test_invalid_and_overlapping_intervals_rejected(self):
        for intervals in ([Interval(at(0), at(3), "ON"), Interval(at(2), at(4), "OFF")],
                          [Interval(at(0), None, "ON"), Interval(at(4), None, "OFF")],
                          [Interval(at(0), at(1), "bad")]):
            with self.assertRaises(ValueError):
                calculate(intervals, at(0), at(8))


if __name__ == "__main__":
    unittest.main()
