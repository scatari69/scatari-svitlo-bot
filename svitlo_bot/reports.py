"""Calendar periods and Ukrainian charts for electricity observations."""

from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from threading import Lock

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

from .statistics import KYIV, calculate

_plot_lock = Lock()


def selected_period(kind, value, now):
    formats = {'day': '%d.%m.%Y', 'month': '%m.%Y', 'year': '%Y'}
    if kind not in formats:
        raise ValueError('Unsupported period')
    try:
        selected = datetime.strptime(value, formats[kind]).date()
        if selected.strftime(formats[kind]) != value or selected.year < 1970:
            raise ValueError('Invalid date')
    except (ValueError, OverflowError) as exc:
        raise ValueError('Invalid date') from exc
    today = now.astimezone(KYIV).date()
    first = selected if kind == 'day' else selected.replace(day=1) if kind == 'month' else selected.replace(month=1, day=1)
    current = today if kind == 'day' else today.replace(day=1) if kind == 'month' else today.replace(month=1, day=1)
    if first > current:
        raise ValueError('Future period')
    if first == current:
        return period(kind, now)
    following = first + timedelta(days=1) if kind == 'day' else date(first.year + (first.month == 12), first.month % 12 + 1, 1) if kind == 'month' else date(first.year + 1, 1, 1)
    return period(kind, datetime.combine(following, time.min, KYIV), previous=True)


def period(kind, current, previous=False):
    """Return UTC bounds, bucket boundaries and local labels for a calendar period."""
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError('Timezone is required')
    local = current.astimezone(KYIV)
    day = local.date()
    if kind == 'day':
        first = day - timedelta(days=int(previous))
        last = first + timedelta(days=1)
    elif kind == 'month':
        first = date(day.year, day.month, 1)
        if previous:
            first = (first - timedelta(days=1)).replace(day=1)
        last = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    elif kind == 'year':
        first = date(day.year - int(previous), 1, 1)
        last = date(first.year + 1, 1, 1)
    else:
        raise ValueError('Unsupported period')
    start = datetime.combine(first, time.min, KYIV).astimezone(timezone.utc)
    finish = datetime.combine(last, time.min, KYIV).astimezone(timezone.utc)
    end = finish if previous else min(finish, current.astimezone(timezone.utc))
    end = max(start, end)
    boundaries = [start]
    if kind == 'day':
        while boundaries[-1] + timedelta(hours=1) < end:
            boundaries.append(boundaries[-1] + timedelta(hours=1))
    else:
        cursor = first
        while True:
            cursor = cursor + timedelta(days=1) if kind == 'month' else date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
            boundary = datetime.combine(cursor, time.min, KYIV).astimezone(timezone.utc)
            if boundary >= end:
                break
            boundaries.append(boundary)
    if end > start:
        boundaries.append(end)
    labels = []
    for boundary in boundaries[:-1]:
        local_boundary = boundary.astimezone(KYIV)
        labels.append(local_boundary.strftime('%H:%M %z' if kind == 'day' else '%d' if kind == 'month' else '%m'))
    return start, end, boundaries, labels


def duration(value):
    minutes = int(value.total_seconds() // 60)
    return f'{minutes // 60} год {minutes % 60:02d} хв'


def summary(location, kind, start, end, result, intervals=(), generated_at=None):
    names = {'day': 'добу', 'month': 'місяць', 'year': 'рік'}
    share = f'{result.on_share * 100:.1f}%' if result.on_share is not None else 'немає даних'
    ongoing = any(interval.state == 'OFF' and interval.start < end and (interval.end is None or interval.end >= end) for interval in intervals)
    text = (f"📊 Статистика за {names[kind]}: {location}\n"
            f"Період: {start.astimezone(KYIV):%d.%m.%Y %H:%M} – {end.astimezone(KYIV):%d.%m.%Y %H:%M}\n"
            f"🟢 Зі світлом: {duration(result.on)}\n🔴 Без світла: {duration(result.off)}\n"
            f"⚪ Немає даних: {duration(result.unknown)}\nВідключень: {result.outages}\n"
            f"Найдовше відключення в періоді: {duration(result.longest_outage)}\n"
            f"Покриття даними: {result.coverage * 100:.1f}%\nСвітло за відомий час: {share}")
    if ongoing:
        text += '\n⚠️ На кінець періоду відключення тривало.'
    if generated_at is not None:
        text += f"\nСформовано: {generated_at.astimezone(KYIV):%d.%m.%Y %H:%M:%S %z}"
    return text


def chart(intervals, boundaries, labels):
    values = [calculate(intervals, start, end) for start, end in zip(boundaries, boundaries[1:])]
    with _plot_lock:
        fig, ax = plt.subplots(figsize=(max(8, len(labels) * .33), 4))
        try:
            x = list(range(len(values)))
            on = [value.on.total_seconds() / 3600 for value in values]
            off = [value.off.total_seconds() / 3600 for value in values]
            unknown = [value.unknown.total_seconds() / 3600 for value in values]
            ax.bar(x, on, color='#269b55', label='Світло є')
            ax.bar(x, off, bottom=on, color='#d9534f', label='Світла немає')
            ax.bar(x, unknown, bottom=[a + b for a, b in zip(on, off)], color='#999999', label='Немає даних')
            ax.set_ylabel('Години')
            ax.set_xticks(x, labels, rotation=90 if len(labels) > 12 else 0, fontsize=7)
            ax.legend(loc='upper right')
            fig.tight_layout()
            output = BytesIO()
            fig.savefig(output, format='png', dpi=120)
            return output.getvalue()
        finally:
            plt.close(fig)
