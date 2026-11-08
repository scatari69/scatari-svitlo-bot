"""Aggregate operational status without exposing source settings or tokens."""


async def snapshot(pool):
    return await pool.fetchrow("""
        SELECT
          (SELECT count(*) FROM monitoring_sources s JOIN locations l ON l.id=s.location_id
            LEFT JOIN users u ON u.id=l.owner_id WHERE NOT s.paused AND (l.owner_id=174100936 OR u.approved=true)) AS sources,
          (SELECT count(*) FROM monitoring_sources s JOIN locations l ON l.id=s.location_id
            LEFT JOIN users u ON u.id=l.owner_id
            LEFT JOIN LATERAL (SELECT state,valid_until FROM observations WHERE location_id=l.id ORDER BY observed_at DESC LIMIT 1) o ON true
            WHERE NOT s.paused AND (l.owner_id=174100936 OR u.approved=true) AND (o.state IS NULL OR o.state='UNKNOWN' OR o.valid_until <= now())) AS unknown_sources,
          (SELECT count(*) FROM locations l LEFT JOIN users u ON u.id=l.owner_id
            WHERE (l.owner_id=174100936 OR u.approved=true) AND l.schedule_source IN (1,2,3) AND l.region IS NOT NULL AND l.queue IS NOT NULL) AS schedules,
          (SELECT count(*) FROM locations l LEFT JOIN users u ON u.id=l.owner_id
            WHERE (l.owner_id=174100936 OR u.approved=true) AND l.schedule_source IN (1,2,3) AND l.region IS NOT NULL AND l.queue IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM schedule_versions s WHERE s.location_id=l.id AND s.day=(now() AT TIME ZONE 'Europe/Kyiv')::date
                AND s.source=l.schedule_source AND s.region=l.region AND s.queue=l.queue AND s.checked_at >= now()-interval '35 minutes')) AS stale_schedules,
          (SELECT count(*) FROM notification_queue WHERE NOT delivered AND NOT abandoned) AS queued,
          (SELECT count(*) FROM notification_queue WHERE NOT delivered AND NOT abandoned AND next_attempt <= now()) AS due,
          (SELECT CASE WHEN min(next_attempt) IS NULL THEN NULL ELSE GREATEST(0,extract(epoch FROM now()-min(next_attempt)))::bigint END FROM notification_queue
            WHERE NOT delivered AND NOT abandoned AND next_attempt <= now()) AS delay_seconds,
          (SELECT count(*) FROM notification_queue WHERE abandoned) AS abandoned
    """)


def text(row):
    delay = f"{row['delay_seconds']} с" if row['delay_seconds'] is not None else 'немає'
    return (f"🩺 Діагностика\nДжерела моніторингу: {row['sources']}; стан невідомий: {row['unknown_sources']}\n"
            f"Графіки: {row['schedules']}; давно не оновлювалися або немає даних: {row['stale_schedules']}\n"
            f"У черзі: {row['queued']}; час відправити: {row['due']}; найбільша затримка: {delay}\n"
            f"Скасованих або недоставлених завдань за весь час: {row['abandoned']}\n"
            "Джерела, задані через змінні сервера, у кількість джерел не входять.")
