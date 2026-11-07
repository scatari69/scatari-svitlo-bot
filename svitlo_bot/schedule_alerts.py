"""Persist schedule versions and queue notifications for their transitions."""

import asyncio
import hashlib
import json
from datetime import datetime, time, timedelta, timezone

import aiohttp

from .schedules import URLS, schedule_for
from .statistics import KYIV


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


def important_change(old, new, day, now):
    if old['available'] != new['available'] or old['emergency'] != new['emergency']:
        return True
    local_now = now.astimezone(KYIV)
    cutoff = local_now.strftime('%H:00' if local_now.minute < 30 else '%H:30') if day == local_now.date() else '00:00'
    return any(old['slots'].get(label) != state for label, state in new['slots'].items() if label >= cutoff)


async def update_day(pool, location, day, result, previous_state, fetched_at, now, checked_at=None):
    content = {'schedule': result, 'previous_state': previous_state}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location['id'])
            current = await conn.fetchrow('SELECT schedule_source, region, queue FROM locations WHERE id=$1', location['id'])
            if not current or (current['schedule_source'], current['region'], current['queue']) != (location['schedule_source'], location['region'], location['queue']):
                return
            old = await conn.fetchrow('SELECT * FROM schedule_versions WHERE location_id=$1 AND day=$2 FOR UPDATE', location['id'], day)
            changed = not old or old['fingerprint'] != fingerprint or (old['source'], old['region'], old['queue']) != (location['schedule_source'], location['region'], location['queue'])
            revision = (old['revision'] + 1 if old else 1) if changed else old['revision']
            await conn.execute("""
                INSERT INTO schedule_versions(location_id,day,source,region,queue,fingerprint,revision,content,checked_at,fetched_at)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10)
                ON CONFLICT(location_id,day) DO UPDATE SET source=EXCLUDED.source,region=EXCLUDED.region,queue=EXCLUDED.queue,
                    fingerprint=EXCLUDED.fingerprint,revision=EXCLUDED.revision,content=EXCLUDED.content,
                    checked_at=EXCLUDED.checked_at,fetched_at=EXCLUDED.fetched_at
            """, location['id'], day, location['schedule_source'], location['region'], location['queue'], fingerprint, revision, encoded, checked_at or now, fetched_at)
            if changed:
                await conn.execute("""UPDATE notification_queue SET abandoned=true
                    WHERE location_id=$1 AND schedule_day=$2 AND NOT delivered AND NOT abandoned""", location['id'], day)
                old_content = json.loads(old['content']) if old and isinstance(old['content'], str) else old['content'] if old else None
                publish = (day > now.astimezone(KYIV).date() and result['available'] and not result['emergency']
                           and (not old_content or not old_content['schedule']['available']))
                modified = old_content and important_change(old_content['schedule'], result, day, now)
                if publish or modified:
                    text = (f"📅 Опубліковано графік на {day:%d.%m.%Y}." if publish else f"📅 Графік на {day:%d.%m.%Y} змінено.")
                    if result['emergency']:
                        text += " ⚠️ Аварійні відключення; графік може не діяти."
                    elif not result['available']:
                        text += " Актуальні дані недоступні."
                    await queue_for_recipients(conn, location, day, revision, f'change:{revision}', text + f"\n📍 {location['name']}", now, None)
            for instant, state in transitions(day, result, previous_state):
                if instant <= now:
                    continue
                label = 'відключення' if state == 'OFF' else 'відновлення електропостачання'
                when = instant.astimezone(KYIV).strftime('%d.%m.%Y о %H:%M')
                text = f"⏰ За графіком {label}: {when}.\n📍 {location['name']}\nФактичний стан може відрізнятися."
                await queue_for_recipients(conn, location, day, revision, f"warning:{revision}:{instant.isoformat()}:{state}", text,
                                           now, instant)


async def queue_for_recipients(conn, location, day, revision, suffix, text, due, deadline):
    event_key = f"schedule:{day.isoformat()}:{suffix}"
    await conn.execute("""
        INSERT INTO notification_queue(location_id,event_key,chat_id,text,next_attempt,schedule_day,schedule_revision,schedule_deadline,schedule_recipient_generation)
        SELECT l.id,$2 || CASE WHEN $7::timestamptz IS NULL THEN '' ELSE ':g' || r.schedule_generation END,r.chat_id,$3,
            CASE WHEN $7::timestamptz IS NULL THEN $4 ELSE GREATEST($4,$7-r.warning_minutes*interval '1 minute') END,
            $5,$6,$7,CASE WHEN $7::timestamptz IS NULL THEN NULL ELSE r.schedule_generation END FROM locations l
        JOIN recipients r ON r.location_id=l.id
        LEFT JOIN users u ON u.id=r.chat_id LEFT JOIN users owner ON owner.id=l.owner_id
        WHERE l.id=$1 AND (l.owner_id=174100936 OR owner.approved=true)
          AND (r.chat_id<0 OR r.chat_id=174100936 OR u.approved=true)
          AND CASE WHEN $7::timestamptz IS NULL THEN r.schedule_updates ELSE r.schedule_warnings END
        ON CONFLICT DO NOTHING
    """, location['id'], event_key, text, due, day, revision, deadline)


async def refresh(pool, cache, now=None):
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KYIV).date()
    locations = await pool.fetch("""SELECT l.id,l.name,l.schedule_source,l.region,l.queue FROM locations l
        LEFT JOIN users u ON u.id=l.owner_id WHERE (l.owner_id=174100936 OR u.approved=true)
        AND l.schedule_source IN (1,2) AND l.region IS NOT NULL AND l.queue IS NOT NULL""")
    responses = {}
    for source in {row['schedule_source'] for row in locations}:
        try:
            data, fetched, stale = await cache.get(URLS[source - 1])
            if not stale and data.get('date_today') == today.isoformat():
                responses[source] = (data, fetched, cache.entries[URLS[source - 1]]['verified_at'])
        except (aiohttp.ClientError, TimeoutError, ValueError):
            continue
    for location in locations:
        if location['schedule_source'] not in responses:
            continue
        data, fetched, checked_at = responses[location['schedule_source']]
        yesterday = schedule_for(data, location['region'], location['queue'], today - timedelta(days=1))
        previous = yesterday['slots']['23:30'] if yesterday and yesterday['available'] and not yesterday['emergency'] else 'UNKNOWN'
        for day in (today, today + timedelta(days=1)):
            result = schedule_for(data, location['region'], location['queue'], day)
            if result is None:
                break
            await update_day(pool, location, day, result, previous, fetched, now, checked_at)
            previous = result['slots']['23:30'] if result['available'] and not result['emergency'] else 'UNKNOWN'


async def run(pool, cache):
    while True:
        await refresh(pool, cache)
        await asyncio.sleep(60)
