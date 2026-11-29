import unittest
from datetime import date, datetime, timedelta, timezone

from svitlo_bot import reports
from svitlo_bot.statistics import Interval, calculate, day_bounds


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
            self.assertTrue(all('+' not in label for label in labels))
            if expected == 25:
                self.assertTrue(any('(1)' in label for label in labels))
                self.assertTrue(any('(2)' in label for label in labels))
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

    def test_previous_calendar_week_handles_dst(self):
        now = datetime(2026, 3, 30, 7, tzinfo=timezone.utc)
        start, end, bounds, labels = reports.period('week', now, previous=True)
        self.assertEqual(start.astimezone(reports.KYIV).date(), date(2026, 3, 23))
        self.assertEqual(end.astimezone(reports.KYIV).date(), date(2026, 3, 30))
        self.assertEqual(end - start, timedelta(hours=167))
        self.assertEqual(len(labels), 7)
        self.assertEqual(len(bounds), 8)
        start, end, _, _ = reports.period('week', datetime(2026, 10, 26, 8, tzinfo=timezone.utc), previous=True)
        self.assertEqual(start.astimezone(reports.KYIV).date(), date(2026, 10, 19))
        self.assertEqual(end - start, timedelta(hours=169))

    def test_week_and_month_charts_cover_requested_calendar_days(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        original = Axes.set_yticks
        rows = []
        def capture(axis, ticks, labels=None, *args, **kwargs):
            if labels:
                rows.append(labels)
            return original(axis, ticks, labels, *args, **kwargs)
        now = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
        start, end, bounds, labels = reports.period('week', now)
        self.assertEqual(start.astimezone(reports.KYIV).date(), date(2026, 11, 3))
        self.assertEqual(end, now)
        with patch.object(Axes, 'set_yticks', capture):
            self.assertTrue(reports.chart([], bounds, labels, 'week').startswith(b'\x89PNG'))
        self.assertEqual(len(rows[-1]), 7)
        self.assertIn('03.11', rows[-1][0])
        self.assertIn('09.11', rows[-1][-1])
        start, end, bounds, labels = reports.period('month', now, previous=True)
        with patch.object(Axes, 'set_yticks', capture):
            reports.chart([], bounds, labels, 'month')
        self.assertEqual(len(rows[-1]), 5)
        self.assertEqual(rows[-1][0], '01.10–07.10')
        self.assertEqual(rows[-1][-1], '29.10–31.10')
        self.assertTrue(rows[-1][-2].endswith('!'))  # October 25 has 25 hours.

    def test_week_chart_does_not_fill_future_actual_time_from_plan(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        now = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
        start, end, bounds, labels = reports.period('week', now)
        day = now.astimezone(reports.KYIV).date()
        day_start, _ = day_bounds(day)
        plans = {day: {'schedule': {'available': True, 'emergency': False,
                 'slots': {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}},
                 'checked_at': now}}
        bars = []
        original = Axes.barh
        def capture(axis, *args, **kwargs):
            bars.append((args[0], args[1], kwargs.get('color')))
            return original(axis, *args, **kwargs)
        with patch.object(Axes, 'barh', capture):
            reports.chart([], bounds, labels, 'week', plans)
        actual = [item for item in bars if item[0] == 6 * 1.25]
        self.assertEqual(len(actual), 1)
        self.assertEqual(actual[0][1], (now - day_start).total_seconds() / 3600)

    def test_png_and_summary_with_partial_data(self):
        now = datetime(2026, 2, 2, 12, tzinfo=timezone.utc)
        start, end, boundaries, labels = reports.period('day', now, previous=True)
        intervals = [Interval(start, start + timedelta(hours=3), 'ON'), Interval(start + timedelta(hours=3), start + timedelta(hours=5), 'OFF')]
        total = calculate(intervals, start, end)
        per_bucket = [calculate(intervals, a, b) for a, b in zip(boundaries, boundaries[1:])]
        self.assertEqual(sum((v.on for v in per_bucket), timedelta()), total.on)
        self.assertEqual(sum((v.off for v in per_bucket), timedelta()), total.off)
        self.assertEqual(sum((v.unknown for v in per_bucket), timedelta()), total.unknown)
        self.assertTrue(reports.chart(intervals, boundaries, labels, 'day').startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertIn('Немає даних', reports.summary('Дім', 'day', start, end, total))

    def test_daily_chart_uses_one_actual_band_and_faded_plan(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        start, _ = day_bounds(date(2026, 11, 7))
        end = start + timedelta(hours=1)
        intervals = [Interval(start, start + timedelta(minutes=15), 'OFF'),
                     Interval(start + timedelta(minutes=30), end, 'ON')]
        slots = {f'{hour:02d}:{minute:02d}': ('ON' if hour < 8 else 'OFF')
                 for hour in range(24) for minute in (0, 30)}
        plan = {'schedule': {'date': '2026-11-07', 'available': True, 'emergency': False, 'slots': slots},
                'fetched_at': start, 'checked_at': start}
        bars = []
        original = Axes.barh
        def capture(axis, *args, **kwargs):
            bars.append((args[0], args[1], kwargs.get('left', 0), kwargs.get('color')))
            return original(axis, *args, **kwargs)
        with patch.object(Axes, 'barh', capture):
            reports.chart(intervals, [start, end], ['00:00'], 'day', plan)
        self.assertEqual([(row, width, left) for row, width, left, _ in bars],
                         [(0, 1, 0), (0, .25, 0), (0, .5, .5), (.46, 24, 0), (.46, 8, 0), (.46, 16, 8)])
        self.assertNotEqual(bars[2][3], bars[4][3])
        self.assertNotEqual(bars[1][3], bars[5][3])

    def test_daily_chart_keeps_dst_plan_unknown(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        start, end = day_bounds(date(2026, 10, 25))
        plan = {'schedule': {'date': '2026-10-25', 'available': True, 'emergency': False,
                             'slots': {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}},
                'fetched_at': start, 'checked_at': start}
        bars = []
        original = Axes.barh
        def capture(axis, *args, **kwargs):
            bars.append((args[0], args[1]))
            return original(axis, *args, **kwargs)
        with patch.object(Axes, 'barh', capture):
            reports.chart([], [start, end], ['00:00'], 'day', plan)
        self.assertEqual(bars, [(0, 25), (.46, 25)])

    def test_continuous_observations_render_as_one_segment(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        start, _ = day_bounds(date(2026, 11, 7))
        intervals = [Interval(start + timedelta(seconds=30 * i), start + timedelta(seconds=30 * (i + 1)), 'ON') for i in range(120)]
        original = Axes.barh
        bars = []
        def capture(axis, *args, **kwargs):
            bars.append(args[1])
            return original(axis, *args, **kwargs)
        with patch.object(Axes, 'barh', capture):
            reports.chart(intervals, [start, start + timedelta(hours=1)], ['00:00'], 'day')
        self.assertEqual(bars, [1, 1, 24])

    def test_ongoing_at_period_end_and_generation_time(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(hours=2)
        active = [Interval(start, end + timedelta(minutes=1), 'OFF')]
        text = reports.summary('Дім', 'day', start, end, calculate(active, start, end), active, end)
        self.assertIn('На кінець періоду відключення тривало', text)
        self.assertIn('Сформовано: 01.01.2026 04:00:00', text)
        ended = [Interval(start, end - timedelta(minutes=1), 'OFF')]
        self.assertNotIn('відключення тривало', reports.summary('Дім', 'day', start, end, calculate(ended, start, end), ended))


class SavedPlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_wrong_date_and_invalid_data(self):
        from unittest.mock import AsyncMock, patch
        day = date(2026, 11, 9)
        stamp = datetime(2026, 11, 9, tzinfo=timezone.utc)
        valid = {'schedule': {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': {'00:00': 'OFF'}}}
        row = {'day': day, 'content': valid, 'fetched_at': stamp, 'checked_at': stamp}
        with patch('svitlo_bot.db.saved_plans', AsyncMock(return_value=[row])) as fetch:
            self.assertEqual((await reports.saved_plan(object(), 1, 2, day))['schedule']['slots']['00:00'], 'OFF')
            self.assertEqual(fetch.await_args.args[1:], (1, 2, day, day))
            valid['schedule']['date'] = '2026-11-08'
            self.assertIsNone(await reports.saved_plan(object(), 1, 2, day))
            row['content'] = '{invalid'
            self.assertIsNone(await reports.saved_plan(object(), 1, 2, day))
