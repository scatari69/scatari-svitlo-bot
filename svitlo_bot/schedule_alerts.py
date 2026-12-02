"""Persist schedule versions and queue notifications for their transitions."""

import asyncio
import hashlib
import json
import math
from datetime import datetime, time, timedelta, timezone

import aiohttp

from .schedules import schedule_for, schedule_url
from .statistics import KYIV, day_bounds


def local_time(day, label):
    hour, minute = map(int, label.split(':'))
    naive = datetime.combine(day, time(hour, minute))
    candidates = {naive.replace(tzinfo=KYIV, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
    candidates = {value for value in candidates if value.astimezone(KYIV).replace(tzinfo=None) == naive}
    # Ambiguous and nonexistent local slots cannot be turned into a trustworthy alert.
    return next(iter(candidates)) if len(candidates) == 1 else None


def transitions(day, result, previous_state):
    if not result['available'] or result['emergency']:
        return []
    previous = previous_state
    changes = []
    for label, state in result['slots'].items():
        if state in ('ON', 'OFF') and previous in ('ON', 'OFF') and state != previous:
            instant = local_time(day, label)
            if instant is not None:
                changes.append((instant, state))
        previous = state
    return changes


def important_change(old, new):
    if old['available'] != new['available']:
        return True
    return old['slots'] != new['slots']


def duration(minutes):
    hours, minutes = divmod(minutes, 60)
    return ' '.join(part for part in (f'{hours} год' if hours else '', f'{minutes} хв' if minutes else '') if part) or '0 хв'


def warning_message(name, state, instant, now=None):
    minutes = max(1, math.ceil((instant - (now or datetime.now(timezone.utc))).total_seconds() / 60))
    word = 'хвилин' if 11 <= minutes % 100 <= 14 else 'хвилину' if minutes % 10 == 1 else 'хвилини' if 2 <= minutes % 10 <= 4 else 'хвилин'
    label = 'відключення електроенергії' if state == 'OFF' else 'відновлення електропостачання'
    return f'🔌 Через {minutes} {word} {label} за графіком.\n📍 {name}'


def format_schedule_day(day, label, result):
    header = f'📅 {label} ({day:%d.%m.%Y})'
    if not result:
        return header + '\n⚪ Дані графіка відсутні.'
    if result['emergency']:
        header += '\n⚠️ Аварійні відключення, опублікований графік може не діяти.'
    if not result['available']:
        return header + '\n⚪ Графік не опубліковано.'
    slots = list(result['slots'].items())
    totals = {state: sum(30 for _, value in slots if value == state) for state in ('ON', 'OFF', 'UNKNOWN')}
    header += f"\n❌ Без світла {duration(totals['OFF'])}\n💡 Зі світлом {duration(totals['ON'])}"
    if totals['UNKNOWN']:
        header += f"\n⚪ Немає даних {duration(totals['UNKNOWN'])}"
    lines = [header, '']
    if day_bounds(day)[1] - day_bounds(day)[0] != timedelta(days=1):
        lines.append('⚠️ Перехід часу: тривалість наведено за місцевими позначками графіка.')
    first, state = slots[0]
    start_index = 0
    for index, (boundary, new_state) in enumerate(slots[1:] + [('00:00', None)], 1):
        if new_state != state:
            icon = {'ON': '🟢', 'OFF': '🔴', 'UNKNOWN': '⚪'}[state]
            suffix = ' — немає даних' if state == 'UNKNOWN' else ''
            lines.append(f'{icon} {first} ━ {boundary} ({duration((index - start_index) * 30)}){suffix}')
            first, state, start_index = boundary, new_state, index
    return '\n'.join(lines)


def format_schedule_update(name, today, results, heading='❗️ ОНОВЛЕННЯ ГРАФІКА', details=(), day_notes=None):
    day_notes = day_notes or {}
    current_result = results.get(today)
    parts = [heading, f'📍 {name}']
    parts.extend(details)
    current = format_schedule_day(today, 'СЬОГОДНІ', current_result)
    if today in day_notes:
        current += '\n' + day_notes[today]
    parts.append(current)
    tomorrow = today + timedelta(days=1)
    next_day = results.get(tomorrow)
    if next_day and (next_day['available'] or next_day['emergency']):
        following = format_schedule_day(tomorrow, 'ЗАВТРА', next_day)
        if tomorrow in day_notes:
            following += '\n' + day_notes[tomorrow]
        parts.append(following)
    return '\n\n'.join(parts)


async def update_day(pool, location, day, result, previous_state, fetched_at, now, checked_at=None):
    await update_days(pool, location, [(day, result, previous_state)], fetched_at, now, checked_at)


async def update_days(pool, location, days, fetched_at, now, checked_at=None):
    if not days:
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location['id'])
            current = await conn.fetchrow('SELECT schedule_source, region, queue, emergency_state FROM locations WHERE id=$1', location['id'])
            if not current or (current['schedule_source'], current['region'], current['queue']) != (location['schedule_source'], location['region'], location['queue']):
                return
            updates = []
            revisions = {}
            today = now.astimezone(KYIV).date()
            results = {day: result for day, result, _ in days}
            for day, result, previous_state in days:
                if day == today and result.get('emergency_known') is False and current['emergency_state'] is True:
                    result = {**result, 'emergency': True}
                    results[day] = result
                revision, notify = await _update_day(conn, location, day, result, previous_state, fetched_at, now, checked_at)
                revisions[day] = revision
                if notify:
                    updates.append((day, revision))
            if updates:
                await conn.execute("""UPDATE notification_queue SET abandoned=true
                    WHERE location_id=$1 AND schedule_day IS NOT NULL AND schedule_deadline IS NULL AND NOT emergency_alert
                      AND NOT delivered AND NOT abandoned""", location['id'])
                anchor = today if today in revisions else updates[0][0]
                event_day, event_revision = updates[-1]
                text = format_schedule_update(location['name'], today, results)
                await queue_for_recipients(conn, location, anchor, revisions[anchor], f'change:{event_day}:{event_revision}', text, now, None)
            if today in results and results[today].get('emergency_known', True):
                emergency = results[today]['emergency']
                if current['emergency_state'] != emergency:
                    await conn.execute('UPDATE locations SET emergency_state=$2 WHERE id=$1', location['id'], emergency)
                    if not updates:
                        await conn.execute('''UPDATE notification_queue SET text=$3 WHERE location_id=$1 AND schedule_day=$2
                            AND schedule_deadline IS NULL AND NOT emergency_alert AND NOT delivered AND NOT abandoned''',
                            location['id'], today, format_schedule_update(location['name'], today, results))
                    if current['emergency_state'] is not None or emergency:
                        await conn.execute('''UPDATE notification_queue SET abandoned=true WHERE location_id=$1
                            AND emergency_alert AND schedule_day IS NOT NULL AND NOT delivered AND NOT abandoned''', location['id'])
                        text = ('⚠️ Запроваджено екстрені відключення. Опублікований графік може не діяти.' if emergency
                                else '✅ За даними джерела екстрені відключення скасовано.') + f"\n📍 {location['name']}"
                        await queue_for_recipients(conn, location, today, revisions[today], f'emergency:{revisions[today]}', text, now, None, emergency=True)


async def _update_day(conn, location, day, result, previous_state, fetched_at, now, checked_at):
    content = {'schedule': result, 'previous_state': previous_state}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    old = await conn.fetchrow('SELECT * FROM schedule_versions WHERE location_id=$1 AND day=$2 FOR UPDATE', location['id'], day)
    plan = await conn.fetchrow('SELECT source,region,queue,content FROM daily_plans WHERE location_id=$1 AND day=$2', location['id'], day)
    changed = not old or old['fingerprint'] != fingerprint or (old['source'], old['region'], old['queue']) != (location['schedule_source'], location['region'], location['queue'])
    revision = (old['revision'] + 1 if old else 1) if changed else old['revision']
    await conn.execute("""
        INSERT INTO schedule_versions(location_id,day,source,region,queue,fingerprint,revision,content,checked_at,fetched_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10)
        ON CONFLICT(location_id,day) DO UPDATE SET source=EXCLUDED.source,region=EXCLUDED.region,queue=EXCLUDED.queue,
            fingerprint=EXCLUDED.fingerprint,revision=EXCLUDED.revision,content=EXCLUDED.content,
            checked_at=EXCLUDED.checked_at,fetched_at=EXCLUDED.fetched_at
    """, location['id'], day, location['schedule_source'], location['region'], location['queue'], fingerprint, revision, encoded, checked_at or now, fetched_at)
    if result.get('available') is True and result.get('date') == day.isoformat():
        await conn.execute("""INSERT INTO daily_plans(location_id,day,source,region,queue,content,checked_at,fetched_at)
            VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8)
            ON CONFLICT(location_id,day) DO UPDATE SET source=EXCLUDED.source,region=EXCLUDED.region,
                queue=EXCLUDED.queue,content=EXCLUDED.content,checked_at=EXCLUDED.checked_at,fetched_at=EXCLUDED.fetched_at
            WHERE daily_plans.checked_at<=EXCLUDED.checked_at""", location['id'], day, location['schedule_source'],
            location['region'], location['queue'], encoded, checked_at or now, fetched_at)
    notify = False
    if changed:
        await conn.execute('''UPDATE notification_queue SET schedule_revision=$3 WHERE location_id=$1 AND schedule_day=$2
            AND emergency_alert AND NOT delivered AND NOT abandoned''', location['id'], day, revision)
        await conn.execute("""UPDATE notification_queue SET abandoned=true
            WHERE location_id=$1 AND schedule_day=$2 AND schedule_deadline IS NOT NULL
              AND NOT delivered AND NOT abandoned""", location['id'], day)
        old_content = json.loads(old['content']) if old and isinstance(old['content'], str) else old['content'] if old else None
        if old_content and (old_content['schedule']['emergency'] or result['emergency']):
            saved = None
            if plan and (plan['source'], plan['region'], plan['queue']) == (location['schedule_source'], location['region'], location['queue']):
                saved = json.loads(plan['content']) if isinstance(plan['content'], str) else plan['content']
            baseline = saved['schedule'] if saved else None
            schedule_changed = bool(result['available'] and (not baseline or important_change(baseline, result)))
        else:
            schedule_changed = bool(old_content and important_change(old_content['schedule'], result))
        publish = (day > now.astimezone(KYIV).date() and result['available'] and not result['emergency']
                   and not old_content)
        notify = bool(publish or schedule_changed)
        if not notify:
            await conn.execute("""UPDATE notification_queue SET schedule_revision=$3
                WHERE location_id=$1 AND schedule_day=$2 AND schedule_deadline IS NULL
                  AND NOT delivered AND NOT abandoned""", location['id'], day, revision)
    for instant, state in transitions(day, result, previous_state):
        if instant <= now:
            continue
        text = warning_message(location['name'], state, instant, now)
        await queue_for_recipients(conn, location, day, revision, f"warning:{revision}:{instant.isoformat()}:{state}", text, now, instant)
    return revision, notify


async def queue_for_recipients(conn, location, day, revision, suffix, text, due, deadline, emergency=False):
    event_key = f"schedule:{day.isoformat()}:{suffix}"
    await conn.execute("""
        INSERT INTO notification_queue(location_id,event_key,chat_id,text,next_attempt,schedule_day,schedule_revision,schedule_deadline,schedule_recipient_generation,emergency_alert)
        SELECT l.id,$2 || CASE WHEN $7::timestamptz IS NULL THEN '' ELSE ':g' || r.schedule_generation END,r.chat_id,$3,
            CASE WHEN $7::timestamptz IS NULL THEN $4 ELSE GREATEST($4,$7-r.warning_minutes*interval '1 minute') END,
            $5,$6,$7,CASE WHEN $7::timestamptz IS NULL THEN NULL ELSE r.schedule_generation END,$8 FROM locations l
        JOIN recipients r ON r.location_id=l.id
        LEFT JOIN users u ON u.id=r.chat_id LEFT JOIN users owner ON owner.id=l.owner_id
        WHERE l.id=$1 AND (l.owner_id=174100936 OR owner.approved=true)
          AND (r.chat_id<0 OR r.chat_id=174100936 OR u.approved=true)
          AND CASE WHEN $8 THEN l.emergency_notifications WHEN $7::timestamptz IS NULL THEN r.schedule_updates ELSE r.schedule_warnings END
        ON CONFLICT DO NOTHING
    """, location['id'], event_key, text, due, day, revision, deadline, emergency)


async def refresh(pool, cache, now=None):
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KYIV).date()
    locations = await pool.fetch("""SELECT l.id,l.name,l.schedule_source,l.region,l.queue FROM locations l
        LEFT JOIN users u ON u.id=l.owner_id WHERE (l.owner_id=174100936 OR u.approved=true)
        AND l.schedule_source IN (1,2,3) AND l.region IS NOT NULL AND l.queue IS NOT NULL""")
    responses = {}
    urls = set()
    for location in locations:
        try:
            urls.add(schedule_url(location['schedule_source'], location['region']))
        except (IndexError, ValueError):
            continue
    for url in sorted(urls):
        try:
            data, fetched, stale = await cache.get(url)
            if not stale and data.get('date_today') == today.isoformat():
                responses[url] = (data, fetched, cache.entries[url]['verified_at'])
        except (aiohttp.ClientError, TimeoutError, ValueError):
            continue
    for location in locations:
        try:
            url = schedule_url(location['schedule_source'], location['region'])
        except (IndexError, ValueError):
            continue
        if url not in responses:
            continue
        data, fetched, checked_at = responses[url]
        yesterday = schedule_for(data, location['region'], location['queue'], today - timedelta(days=1))
        previous = yesterday['slots']['23:30'] if yesterday and yesterday['available'] and not yesterday['emergency'] else 'UNKNOWN'
        days = []
        for day in (today, today + timedelta(days=1)):
            result = schedule_for(data, location['region'], location['queue'], day)
            if result is None:
                break
            days.append((day, result, previous))
            previous = result['slots']['23:30'] if result['available'] and not result['emergency'] else 'UNKNOWN'
        await update_days(pool, location, days, fetched, now, checked_at)


async def run(pool, cache):
    while True:
        await refresh(pool, cache)
        await asyncio.sleep(60)
