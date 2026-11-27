"""Build outage messages from local observations and saved schedules."""

import json
from datetime import timedelta

from .schedule_alerts import duration, local_time
from .statistics import KYIV, day_bounds


def schedule_context(rows, instant, state='OFF'):
    day = instant.astimezone(KYIV).date()
    schedules = {row['day']: json.loads(row['content']) if isinstance(row['content'], str) else row['content'] for row in rows}
    current = schedules.get(day, {}).get('schedule')
    if not current:
        return 'unknown', None
    emergency = current['emergency']
    if not current['available'] or day_bounds(day)[1] - day_bounds(day)[0] != timedelta(days=1):
        return ('emergency' if emergency else 'unknown'), None

    slots = []
    for date, content in sorted(schedules.items()):
        result = content.get('schedule')
        if not result or not result['available'] or (result['emergency'] and not emergency) or day_bounds(date)[1] - day_bounds(date)[0] != timedelta(days=1):
            continue
        values = sorted(result['slots'].items())
        for index, (label, slot_state) in enumerate(values):
            start = local_time(date, label)
            end = local_time(date, values[index + 1][0]) if index + 1 < len(values) else local_time(date + timedelta(days=1), '00:00')
            if start and end and start < end:
                slots.append((start, end, slot_state, date))
    slots.sort(key=lambda slot: slot[0])
    lower, upper = instant - timedelta(minutes=15), instant + timedelta(minutes=15)
    nearby = [slot for slot in slots if slot[0] <= upper and slot[1] >= lower]
    if any(slot_state == state for _, _, slot_state, _ in nearby):
        status = 'planned'
    else:
        cursor = lower
        for start, end, slot_state, _ in nearby:
            if end <= lower:
                continue
            if start > cursor or slot_state == 'UNKNOWN':
                break
            cursor = max(cursor, end)
            if cursor >= upper:
                break
        status = 'unplanned' if cursor >= upper else 'unknown'

    if emergency:
        status = 'emergency'

    cursor, saw_state, upcoming = instant, False, None
    for start, end, slot_state, date in slots:
        if end <= instant:
            continue
        if start > cursor or slot_state == 'UNKNOWN':
            break
        if slot_state == state:
            saw_state = True
        elif saw_state:
            upcoming = [start, end, date]
            break
        cursor = max(cursor, end)
    if upcoming:
        for start, end, slot_state, date in slots:
            if start < upcoming[1]:
                continue
            if start != upcoming[1] or slot_state == state or slot_state == 'UNKNOWN' or date != upcoming[2]:
                break
            upcoming[1] = end
        start, end, date = upcoming
        local_start, local_end = start.astimezone(KYIV), end.astimezone(KYIV)
        end_text = '24:00' if local_end.date() != date and local_end.hour == local_end.minute == 0 else local_end.strftime('%H:%M')
        prefix = f'{date:%d.%m.%Y} ' if date != day else ''
        return status, f"{'🟢' if state == 'OFF' else '🔴'} {prefix}{local_start:%H:%M}–{end_text}"
    return status, None


def outage_message(on_duration, exact, status, next_on, state='OFF', earlier_duration=None, earlier_exact=False):
    restoration = state == 'ON'
    if on_duration is None:
        elapsed = '🕑 Тривалість часу без світла невідома.' if restoration else '🕑 Тривалість часу зі світлом невідома.'
    else:
        amount = duration(int(on_duration.total_seconds() // 60))
        label = 'Світла не було' if restoration else 'Світло було'
        elapsed = f"🕑 {label}{'' if exact else ' щонайменше'}: {amount}"
    if earlier_duration is not None:
        amount = duration(int(earlier_duration.total_seconds() // 60))
        label = 'останньої підтвердженої зміни' if earlier_exact else 'попереднього спостереження'
        state_label = 'Світла не було' if restoration else 'Світло було'
        elapsed = f"🕑 {state_label} (від {label}): {amount}"
    labels = {
        'planned': '⚠️ Планове включення, відповідає графіку.' if restoration else '⚠️ Планове відключення відповідає графіку.',
        'unplanned': '⚠️ Включення не відповідає графіку.' if restoration else '⚠️ Відключення не відповідає графіку.',
        'unknown': '⚠️ Немає актуального графіка для порівняння.',
        'emergency': '⚠️ Діють аварійні відключення; графік може не діяти.',
    }
    next_label = 'вимкнення' if restoration else 'ввімкнення'
    heading = f'Орієнтовне {next_label} за опублікованим графіком' if status == 'emergency' and next_on else f'Наступне {next_label}'
    return f"{elapsed}\n\n{labels[status]}\n\n📅 {heading}:\n{next_on or '⚪ Невідомо за графіком.'}"


async def outage_context(conn, location_id, instant, state='OFF', source=None):
    cursor, first, earlier, exact, earlier_exact, interrupted = instant, None, None, False, False, False
    previous_state = 'OFF' if state == 'ON' else 'ON'
    async for row in conn.cursor("""SELECT state,source,observed_at,valid_until FROM observations
        WHERE location_id=$1 AND observed_at<$2 AND observed_at >= COALESCE(
            (SELECT created_at FROM monitoring_sources WHERE location_id=$1 AND kind=$3), '-infinity'::timestamptz)
        ORDER BY observed_at DESC""", location_id, instant, source):
        if source is not None and row['source'] != source:
            break
        if row['valid_until'] < cursor:
            interrupted = True
        if row['state'] == 'UNKNOWN':
            interrupted, cursor = True, row['observed_at']
            continue
        if row['state'] != previous_state:
            if interrupted:
                earlier_exact = earlier is not None and row['state'] == state and row['valid_until'] >= cursor
            else:
                exact = row['state'] == state
            break
        if interrupted:
            earlier = row['observed_at']
        else:
            first = row['observed_at']
        cursor = row['observed_at']
    day = instant.astimezone(KYIV).date()
    rows = await conn.fetch("""SELECT s.day,s.content FROM schedule_versions s JOIN locations l ON l.id=s.location_id
        WHERE s.location_id=$1 AND s.day BETWEEN $2 AND $3 AND s.source=l.schedule_source AND s.region=l.region AND s.queue=l.queue
          AND s.checked_at >= now()-interval '35 minutes'""", location_id, day - timedelta(days=1), day + timedelta(days=1))
    status, next_on = schedule_context(rows, instant, state)
    return outage_message(instant - first if first else None, exact, status, next_on, state,
                          instant - earlier if earlier else None, earlier_exact)
