"""Calendar periods and Ukrainian charts for electricity observations."""

import json
import textwrap
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from pathlib import Path
from threading import Lock

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Patch

from .statistics import KYIV, calculate, day_bounds

_plot_lock = Lock()
_pixel_font = FontProperties(fname=str(Path(__file__).parent / 'fonts' / 'PressStart2P-Regular.ttf'))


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
    if kind == 'week':
        first = day - timedelta(days=day.weekday() + 7 if previous else 6)
        last = first + timedelta(days=7)
    elif kind == 'day':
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
            cursor = cursor + timedelta(days=1) if kind in ('week', 'month') else date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
            boundary = datetime.combine(cursor, time.min, KYIV).astimezone(timezone.utc)
            if boundary >= end:
                break
            boundaries.append(boundary)
    if end > start:
        boundaries.append(end)
    labels = []
    for boundary in boundaries[:-1]:
        local_boundary = boundary.astimezone(KYIV)
        labels.append(local_boundary.strftime('%H:%M' if kind == 'day' else '%d.%m' if kind in ('week', 'month') else '%m.%Y'))
    if kind == 'day':
        duplicates = {label for label in labels if labels.count(label) > 1}
        for duplicate in duplicates:
            positions = [i for i, label in enumerate(labels) if label == duplicate]
            for number, index in enumerate(positions, 1):
                labels[index] += f' ({number})'
    return start, end, boundaries, labels


def duration(value):
    minutes = int(value.total_seconds() // 60)
    return f'{minutes // 60} год {minutes % 60:02d} хв'


def summary(location, kind, start, end, result, intervals=(), generated_at=None):
    names = {'day': 'добу', 'week': '7 днів', 'month': 'місяць', 'year': 'рік'}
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
        text += f"\nСформовано: {generated_at.astimezone(KYIV):%d.%m.%Y %H:%M:%S}"
    return text


async def saved_plans(pool, owner_id, location_id, first_day, last_day):
    from . import db
    rows = await db.saved_plans(pool, owner_id, location_id, first_day, last_day)
    plans = {}
    for row in rows:
        try:
            content = json.loads(row['content']) if isinstance(row['content'], str) else row['content']
            result = content['schedule']
            if not isinstance(result, dict) or result.get('date') != row['day'].isoformat():
                continue
            if type(result.get('available')) is not bool or type(result.get('emergency')) is not bool or not isinstance(result.get('slots'), dict):
                continue
            plans[row['day']] = {'schedule': result, 'fetched_at': row['fetched_at'], 'checked_at': row['checked_at'],
                                 'latest_emergency': row.get('latest_emergency', False),
                                 'latest_unavailable': row.get('latest_unavailable', False)}
        except (KeyError, TypeError, ValueError):
            continue
    return plans


async def saved_plan(pool, owner_id, location_id, day):
    return (await saved_plans(pool, owner_id, location_id, day, day)).get(day)


def multi_day_chart(segments, start, end, kind, plans):
    colors = {'ON': '#66ed9b', 'OFF': '#ff727d', 'UNKNOWN': '#7b849a'}
    pale = {'ON': '#3c8065', 'OFF': '#9a545f', 'UNKNOWN': '#515c70'}
    first = start.astimezone(KYIV).date()
    days = 7 if kind == 'week' else (date(first.year + (first.month == 12), first.month % 12 + 1, 1) - first).days
    groups = [[first + timedelta(days=i)] for i in range(days)] if kind == 'week' else [
        [first + timedelta(days=j) for j in range(i, min(i + 7, days))] for i in range(0, days, 7)]
    weekdays = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Нд')
    labels = []
    with _plot_lock:
        fig, ax = plt.subplots(figsize=(12, max(5, 2.1 + len(groups) * .75)), facecolor='#101522')
        ax.set_facecolor('#171e2d')
        try:
            for group_index, group in enumerate(groups):
                mark = False
                for index, day in enumerate(group):
                    day_start, day_end = day_bounds(day)
                    if day_start > end:
                        continue
                    seconds = (day_end - day_start).total_seconds()
                    scale = 3600 if kind == 'week' else seconds
                    offset = 0 if kind == 'week' else index
                    actual_end = min(end, day_end)
                    actual_width = max(0, (actual_end - day_start).total_seconds() / scale)
                    y = group_index * 1.25
                    ax.barh(y, actual_width, left=offset, height=.42, color=colors['UNKNOWN'], edgecolor='#101522', linewidth=.7)
                    for segment_start, segment_end, state in segments:
                        left, right = max(day_start, segment_start), min(actual_end, segment_end or actual_end)
                        if left < right:
                            ax.barh(y, (right - left).total_seconds() / scale, left=offset + (left - day_start).total_seconds() / scale,
                                    height=.42, color=colors[state], edgecolor='#101522', linewidth=.5)
                    plan = plans.get(day)
                    result = plan.get('schedule') if plan else None
                    plan_width = seconds / scale
                    ax.barh(y + .46, plan_width, left=offset, height=.42, color=pale['UNKNOWN'], edgecolor='#101522', linewidth=.7)
                    if result:
                        check = plan.get('checked_at')
                        mark |= bool(result.get('emergency') or plan.get('latest_emergency') or plan.get('latest_unavailable')
                                     or not check or min(end, day_end) - check > timedelta(minutes=35))
                        if result.get('available') and seconds == 86400:
                            slots = result.get('slots', {})
                            active, block_start = None, 0
                            for i in range(49):
                                value = slots.get(f'{i // 2:02d}:{30 * (i % 2):02d}') if i < 48 else None
                                if value not in ('ON', 'OFF'):
                                    value = None
                                if value != active:
                                    if active:
                                        ax.barh(y + .46, (i - block_start) * 1800 / scale,
                                                left=offset + block_start * 1800 / scale, height=.42,
                                                color=pale[active], edgecolor='#101522', linewidth=.5)
                                    active, block_start = value, i
                    if seconds != 86400:
                        mark = True
                if kind == 'week':
                    label = f'{weekdays[group[0].weekday()]} {group[0]:%d.%m}'
                else:
                    label = f'{group[0]:%d.%m}–{group[-1]:%d.%m}'
                labels.append(label + (' !' if mark else ''))
            ax.set_yticks([i * 1.25 + .23 for i in range(len(groups))], labels,
                          fontsize=10, fontfamily='DejaVu Sans Mono', color='#e8edf5')
            ax.invert_yaxis()
            if kind == 'week':
                ax.set_xlim(0, 25)
                ax.set_xticks([0, 4, 8, 12, 16, 20, 24], ['00', '04', '08', '12', '16', '20', '24'])
                axis_label = 'Години від початку доби'
            else:
                ax.set_xlim(0, 7)
                ax.set_xticks([i + .5 for i in range(7)], [weekdays[(first.weekday() + i) % 7] for i in range(7)])
                for x in range(8):
                    ax.axvline(x, color='#303b4f', linewidth=.7, zorder=0)
                axis_label = 'Календарні дні'
            ax.set_xlabel(axis_label, color='#c0c9d9', fontsize=10, fontfamily='DejaVu Sans Mono')
            ax.tick_params(axis='x', colors='#c0c9d9', labelsize=9, length=0, pad=8)
            ax.tick_params(axis='y', length=0, pad=10)
            for spine in ax.spines.values():
                spine.set_visible(False)
            height = fig.get_figheight()
            fig.text(.08, 1 - .30 / height, 'СТАТИСТИКА ЕЛЕКТРОПОСТАЧАННЯ',
                     color='#f2f5fb', fontsize=12, fontproperties=_pixel_font, va='top')
            legend = fig.legend(handles=[Patch(facecolor=colors[state], label=label) for state, label in
                                         [('ON', 'Світло є'), ('OFF', 'Світла немає'), ('UNKNOWN', 'Немає даних')]],
                                loc='upper left', bbox_to_anchor=(.08, 1 - .68 / height), ncol=3,
                                frameon=False, fontsize=10, borderaxespad=0)
            plt.setp(legend.get_texts(), color='#e8edf5', fontfamily='DejaVu Sans Mono')
            note = ('Верхня смуга — факт, нижня — останній збережений план. ! — аварійний/неактуальний план або перехід часу.\n'
                    'Майбутній фактичний час порожній. У день переходу часу план невідомий, 23/25 год враховано.')
            fig.text(.08, 1 - 1.05 / height, note, color='#c0c9d9', fontsize=8, va='top', fontfamily='DejaVu Sans Mono')
            fig.tight_layout(rect=(0, 0, 1, 1 - 1.65 / height), pad=1.5)
            output = BytesIO()
            fig.savefig(output, format='png', dpi=120, facecolor=fig.get_facecolor())
            return output.getvalue()
        finally:
            plt.close(fig)


def chart(intervals, boundaries, labels, kind, plan=None):
    colors = {'ON': '#66ed9b', 'OFF': '#ff727d', 'UNKNOWN': '#7b849a'}
    pale = {'ON': '#3c8065', 'OFF': '#9a545f', 'UNKNOWN': '#515c70'}
    if boundaries:
        calculate(intervals, boundaries[0], boundaries[-1])
    segments = []
    for interval in sorted(intervals, key=lambda item: item.start):
        if interval.state == 'UNKNOWN':
            continue
        if segments and segments[-1][2] == interval.state and segments[-1][1] == interval.start:
            segments[-1][1] = interval.end
        else:
            segments.append([interval.start, interval.end, interval.state])
    if kind in ('week', 'month'):
        return multi_day_chart(segments, boundaries[0], boundaries[-1], kind, plan or {})
    if kind == 'day':
        day = boundaries[0].astimezone(KYIV).date()
        day_start, day_end = day_bounds(day)
        hours = int((day_end - day_start).total_seconds() // 3600)
        rows = [(day_start, boundaries[-1], segments, colors), (day_start, day_end, [], pale)]
        row_labels = ['Фактично', 'За графіком']
        unit, limit, axis_label = 3600, hours, 'Місцевий час'
        time_labels = [(day_start + timedelta(hours=i)).astimezone(KYIV).strftime('%H:%M') for i in range(hours)]
        duplicate = {label for label in time_labels if time_labels.count(label) > 1}
        ticks = sorted(set(range(0, hours, 4)) | {i for i, label in enumerate(time_labels) if label in duplicate} | {hours})
        tick_labels = []
        for i in ticks:
            label = '24:00' if i == hours else time_labels[i]
            if label in duplicate:
                label = label[:2] + f'({time_labels[:i + 1].count(label)})'
            tick_labels.append(label)
        note = 'План: збережених даних немає.'
        result = plan.get('schedule') if plan else None
        if result:
            note = 'План: останній збережений графік'
            if plan.get('fetched_at'):
                note += f", отримано {plan['fetched_at'].astimezone(KYIV):%d.%m.%Y %H:%M}"
            if result.get('emergency') or plan.get('latest_emergency'):
                note += ' · аварійні відключення, графік може не діяти'
            if plan.get('latest_unavailable'):
                note += ' · новіший графік недоступний'
            if day == datetime.now(KYIV).date() and (not plan.get('checked_at') or datetime.now(timezone.utc) - plan['checked_at'] > timedelta(minutes=35)):
                note += ' · дані можуть бути застарілими'
            if not result.get('available'):
                note += ' · дані відсутні'
            elif hours != 24:
                note += ' · план недоступний у день переходу часу'
            else:
                slots = result.get('slots', {})
                for i in range(48):
                    slot_start = day_start + timedelta(minutes=30 * i)
                    value = slots.get(f'{i // 2:02d}:{30 * (i % 2):02d}')
                    if value not in ('ON', 'OFF'):
                        continue
                    if rows[1][2] and rows[1][2][-1][2] == value and rows[1][2][-1][1] == slot_start:
                        rows[1][2][-1][1] = slot_start + timedelta(minutes=30)
                    else:
                        rows[1][2].append([slot_start, slot_start + timedelta(minutes=30), value])
        if hours != 24:
            note += f' · доба триває {hours} год'
    else:
        unit, limit, axis_label = {'month': (3600, 25, 'Години від початку доби'),
                                   'year': (86400, 32, 'Фактичні дні від початку місяця')}[kind]
        rows = [(start, end, segments, colors) for start, end in zip(boundaries, boundaries[1:])]
        row_labels = labels
        ticks = {'month': [0, 4, 8, 12, 16, 20, 24], 'year': [0, 5, 10, 15, 20, 25, 30]}[kind]
        tick_labels = [str(tick) for tick in ticks]
    with _plot_lock:
        fig, ax = plt.subplots(figsize=(12, 4.8 if kind == 'day' else max(3.6, 1.9 + len(labels) * .4)), facecolor='#101522')
        ax.set_facecolor('#171e2d')
        try:
            for row, (start, end, row_segments, palette) in enumerate(rows):
                position = row * .46 if kind == 'day' else row
                width = max(0, (end - start).total_seconds() / unit)
                ax.barh(position, width, height=.42 if kind == 'day' else .58, color=palette['UNKNOWN'], edgecolor='#101522', linewidth=1)
                for segment_start, segment_end, state in row_segments:
                    left = max(start, segment_start)
                    right = min(end, segment_end or end)
                    if left < right:
                        ax.barh(position, (right - left).total_seconds() / unit, left=(left - start).total_seconds() / unit,
                                height=.42 if kind == 'day' else .58, color=palette[state], edgecolor='#101522', linewidth=.7)
            ax.set_xlim(0, limit)
            ax.set_xticks(ticks, tick_labels)
            ax.set_yticks([i * .46 for i in range(len(row_labels))] if kind == 'day' else range(len(row_labels)), row_labels, fontsize=10, fontfamily='DejaVu Sans Mono', color='#e8edf5')
            ax.invert_yaxis()
            ax.set_xlabel(axis_label, color='#c0c9d9', fontsize=10, fontfamily='DejaVu Sans Mono')
            ax.tick_params(axis='x', colors='#c0c9d9', labelsize=9, length=0, pad=8)
            ax.tick_params(axis='y', length=0, pad=10)
            ax.set_axisbelow(True)
            ax.xaxis.grid(True, color='#303b4f', linewidth=.7)
            for spine in ax.spines.values():
                spine.set_visible(False)
            height = fig.get_figheight()
            fig.text(.08, 1 - .30 / height, 'СТАТИСТИКА ЕЛЕКТРОПОСТАЧАННЯ',
                     color='#f2f5fb', fontsize=12, fontproperties=_pixel_font, va='top')
            legend = fig.legend(handles=[Patch(facecolor=colors[state], label=label) for state, label in
                                         [('ON', 'Світло є'), ('OFF', 'Світла немає'), ('UNKNOWN', 'Немає даних')]],
                                loc='upper left', bbox_to_anchor=(.08, 1 - .68 / height), ncol=3,
                                frameon=False, fontsize=10, borderaxespad=0)
            plt.setp(legend.get_texts(), color='#e8edf5', fontfamily='DejaVu Sans Mono')
            if kind == 'day':
                fig.text(.08, 1 - 1.05 / height, textwrap.fill(note, 105), color='#c0c9d9', fontsize=8, va='top', fontfamily='DejaVu Sans Mono')
            fig.tight_layout(rect=(0, 0, 1, 1 - (1.65 if kind == 'day' else 1.05) / height), pad=1.5)
            output = BytesIO()
            fig.savefig(output, format='png', dpi=120, facecolor=fig.get_facecolor())
            return output.getvalue()
        finally:
            plt.close(fig)
