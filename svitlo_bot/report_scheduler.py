"""Persist calendar report jobs, including jobs missed while offline."""

import asyncio
from datetime import datetime, time, timedelta, timezone

from .statistics import KYIV


def due_reports(start, end):
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError('Timezone is required')
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    day = start.astimezone(KYIV).date()
    last = end.astimezone(KYIV).date()
    while day <= last:
        candidates = [('day', 10)]
        if day.weekday() == 0:
            candidates.append(('week', 10))
        if day.day == 1:
            candidates.append(('month', 11))
            if day.month == 1:
                candidates.append(('year', 12))
        for kind, hour in candidates:
            due = datetime.combine(day, time(hour), KYIV).astimezone(timezone.utc)
            if start < due <= end:
                yield kind, due
        day += timedelta(days=1)


async def schedule(pool, now=None):
    async with pool.acquire() as conn:
        async with conn.transaction():
            previous = await conn.fetchval("SELECT last_check FROM scheduler_state WHERE name='reports' FOR UPDATE")
            current = now or await conn.fetchval('SELECT now()')
            if current <= previous:
                return 0
            count = 0
            for kind, due in due_reports(previous, current):
                event_key = f"report:{kind}:{due.astimezone(KYIV).date().isoformat()}"
                result = await conn.execute("""
                    INSERT INTO notification_queue(location_id,event_key,chat_id,text,report_kind,report_due)
                    SELECT l.id, $1, r.chat_id, '', $2, $3
                    FROM locations l JOIN recipients r ON r.location_id=l.id
                    LEFT JOIN users u ON u.id=r.chat_id LEFT JOIN users owner ON owner.id=l.owner_id
                    WHERE (l.owner_id=174100936 OR (owner.approved=true AND owner.approved_at <= $3))
                      AND (r.chat_id < 0 OR r.chat_id=174100936 OR (u.approved=true AND u.approved_at <= $3))
                      AND CASE $2 WHEN 'day' THEN r.daily_since WHEN 'week' THEN r.weekly_since WHEN 'month' THEN r.monthly_since ELSE r.yearly_since END <= $3
                    ON CONFLICT DO NOTHING
                """, event_key, kind, due)
                count += int(result.split()[-1])
            await conn.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", current)
            return count


async def run(pool):
    while True:
        await schedule(pool)
        await asyncio.sleep(30)
