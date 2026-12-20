import logging
import asyncpg

from . import power_alerts

POWER_MESSAGES = {
    ('ON', 'OFF'): '🔴 Електропостачання зникло.',
    ('OFF', 'ON'): '🟢 Електропостачання відновлено.',
    ('ON', 'UNKNOWN'): '⚠️ Стан електропостачання невідомий.',
    ('OFF', 'UNKNOWN'): '⚠️ Стан електропостачання невідомий.',
    ('UNKNOWN', 'ON'): '🟢 Зв’язок відновлено. Світло є.',
    ('UNKNOWN', 'OFF'): '🔴 Зв’язок відновлено. Світла немає.',
}


async def connect(dsn: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(dsn)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(746725019)")
                await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version integer PRIMARY KEY)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 1)"):
                    await conn.execute("""
                        CREATE TABLE locations (
                            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                            owner_id bigint NOT NULL,
                            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
                            created_at timestamptz NOT NULL DEFAULT now()
                        )
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (1)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 2)"):
                    await conn.execute("ALTER TABLE locations ADD COLUMN schedule_source smallint, ADD COLUMN region text, ADD COLUMN queue text")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (2)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 3)"):
                    await conn.execute("""
                        CREATE TABLE observations (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            event_key text NOT NULL CHECK (length(event_key) BETWEEN 1 AND 256),
                            source text NOT NULL CHECK (source IN ('zabbix', 'homeassistant', 'snmp')),
                            raw_value text NOT NULL,
                            state text NOT NULL CHECK (state IN ('ON', 'OFF', 'UNKNOWN')),
                            observed_at timestamptz NOT NULL,
                            valid_until timestamptz NOT NULL CHECK (valid_until > observed_at),
                            received_at timestamptz NOT NULL DEFAULT now(),
                            PRIMARY KEY (location_id, event_key),
                            UNIQUE (location_id, observed_at)
                        )
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (3)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 4)"):
                    await conn.execute("""
                        CREATE TABLE users (id bigint PRIMARY KEY, username text, approved boolean NOT NULL DEFAULT false);
                        CREATE TABLE recipients (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            chat_id bigint NOT NULL,
                            PRIMARY KEY(location_id, chat_id)
                        );
                        CREATE TABLE notification_queue (
                            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            event_key text NOT NULL,
                            chat_id bigint NOT NULL,
                            text text NOT NULL,
                            attempts integer NOT NULL DEFAULT 0,
                            next_attempt timestamptz NOT NULL DEFAULT now(),
                            delivered boolean NOT NULL DEFAULT false,
                            abandoned boolean NOT NULL DEFAULT false,
                            UNIQUE (location_id, event_key, chat_id)
                        );
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (4)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 5)"):
                    await conn.execute("""
                        CREATE TABLE monitoring_sources (
                            location_id bigint PRIMARY KEY REFERENCES locations(id) ON DELETE CASCADE,
                            kind text NOT NULL CHECK (kind IN ('zabbix', 'homeassistant', 'snmp')),
                            settings jsonb NOT NULL,
                            secret bytea NOT NULL,
                            revision bigint NOT NULL DEFAULT 1
                        )
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (5)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 6)"):
                    await conn.execute("""
                        ALTER TABLE users ADD COLUMN approved_at timestamptz;
                        UPDATE users SET approved_at=now() WHERE approved=true;
                        ALTER TABLE recipients ADD COLUMN daily_since timestamptz DEFAULT now(),
                            ADD COLUMN monthly_since timestamptz DEFAULT now(),
                            ADD COLUMN yearly_since timestamptz DEFAULT now();
                        ALTER TABLE notification_queue ADD COLUMN report_kind text CHECK (report_kind IN ('day', 'month', 'year')),
                            ADD COLUMN report_due timestamptz, ADD COLUMN image bytea;
                        CREATE TABLE scheduler_state (name text PRIMARY KEY, last_check timestamptz NOT NULL);
                        INSERT INTO scheduler_state(name, last_check) VALUES ('reports', now());
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (6)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 7)"):
                    await conn.execute("""
                        CREATE TABLE schedule_versions (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            day date NOT NULL, source smallint NOT NULL, region text NOT NULL, queue text NOT NULL,
                            fingerprint text NOT NULL, revision bigint NOT NULL, content jsonb NOT NULL,
                            checked_at timestamptz NOT NULL, fetched_at timestamptz NOT NULL,
                            PRIMARY KEY (location_id, day)
                        );
                        ALTER TABLE notification_queue ADD COLUMN schedule_day date,
                            ADD COLUMN schedule_revision bigint, ADD COLUMN schedule_deadline timestamptz;
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (7)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 8)"):
                    await conn.execute("""
                        ALTER TABLE recipients ADD COLUMN schedule_updates boolean NOT NULL DEFAULT true,
                            ADD COLUMN schedule_warnings boolean NOT NULL DEFAULT true,
                            ADD COLUMN warning_minutes smallint NOT NULL DEFAULT 30 CHECK (warning_minutes IN (15,30,60)),
                            ADD COLUMN schedule_generation bigint NOT NULL DEFAULT 1;
                        ALTER TABLE notification_queue ADD COLUMN schedule_recipient_generation bigint;
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (8)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 9)"):
                    await conn.execute("""
                        ALTER TABLE monitoring_sources ADD COLUMN created_at timestamptz NOT NULL DEFAULT now();
                        CREATE TABLE zabbix_event_cursors (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            stream_key text NOT NULL, host_id text NOT NULL, trigger_id text NOT NULL, last_event_id bigint NOT NULL,
                            PRIMARY KEY(location_id, stream_key)
                        );
                        CREATE TABLE zabbix_events (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            stream_key text NOT NULL, event_id bigint NOT NULL, event_at timestamptz NOT NULL,
                            value smallint NOT NULL CHECK(value IN (0,1)), recovery_id text NOT NULL,
                            closed_user_id text NOT NULL, correlation_event_id text NOT NULL,
                            recorded_at timestamptz NOT NULL DEFAULT now(),
                            PRIMARY KEY(location_id, stream_key, event_id)
                        );
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (9)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 10)"):
                    await conn.execute("""
                        CREATE TABLE zabbix_item_cursors (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            stream_key text NOT NULL, host_id text NOT NULL, item_id text NOT NULL,
                            next_clock bigint NOT NULL, PRIMARY KEY(location_id, stream_key)
                        );
                        CREATE TABLE zabbix_item_history (
                            location_id bigint NOT NULL, stream_key text NOT NULL, clock bigint NOT NULL,
                            ns integer NOT NULL, value text NOT NULL,
                            PRIMARY KEY(location_id, stream_key, clock, ns),
                            FOREIGN KEY(location_id, stream_key) REFERENCES zabbix_item_cursors(location_id, stream_key) ON DELETE CASCADE
                        );
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (10)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 11)"):
                    await conn.execute("""
                        ALTER TABLE recipients ADD COLUMN actual_enabled boolean NOT NULL DEFAULT true,
                            ADD COLUMN actual_generation bigint NOT NULL DEFAULT 1;
                        ALTER TABLE notification_queue ADD COLUMN actual_generation bigint NOT NULL DEFAULT 1;
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (11)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 12)"):
                    await conn.execute("""
                        CREATE TABLE zabbix_recovery_streams (
                            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            stream_key text NOT NULL, on_value text NOT NULL, off_value text NOT NULL,
                            max_age integer NOT NULL CHECK (max_age > 0), started_at timestamptz NOT NULL DEFAULT now(),
                            ended_at timestamptz, CHECK (ended_at IS NULL OR ended_at >= started_at)
                        );
                        CREATE UNIQUE INDEX zabbix_recovery_one_active ON zabbix_recovery_streams(location_id) WHERE ended_at IS NULL;
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (12)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 13)"):
                    await conn.execute("ALTER TABLE monitoring_sources ADD COLUMN paused boolean NOT NULL DEFAULT false")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (13)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 14)"):
                    await conn.execute("""
                        ALTER TABLE users ADD COLUMN object_limit integer NOT NULL DEFAULT 0 CHECK (object_limit >= 0);
                        CREATE TABLE subscription_invoices (
                            payload text PRIMARY KEY, user_id bigint NOT NULL, amount integer NOT NULL CHECK (amount > 0),
                            created_at timestamptz NOT NULL DEFAULT now(), reserved_at timestamptz
                        );
                        CREATE TABLE subscription_payments (
                            charge_id text PRIMARY KEY, payload text NOT NULL REFERENCES subscription_invoices(payload),
                            user_id bigint NOT NULL, amount integer NOT NULL, expires_at timestamptz NOT NULL,
                            first_payment boolean NOT NULL DEFAULT false, refunded boolean NOT NULL DEFAULT false
                        );
                        CREATE TABLE subscription_refunds (
                            charge_id text PRIMARY KEY, user_id bigint NOT NULL
                        );
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (14)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 15)"):
                    await conn.execute("""ALTER TABLE subscription_payments
                        ADD COLUMN admin_notice_delivered boolean NOT NULL DEFAULT true,
                        ADD COLUMN admin_notice_abandoned boolean NOT NULL DEFAULT false,
                        ADD COLUMN admin_notice_attempts integer NOT NULL DEFAULT 0,
                        ADD COLUMN admin_notice_next timestamptz NOT NULL DEFAULT now()""")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (15)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 16)"):
                    await conn.execute("""
                        CREATE TABLE daily_plans (
                            location_id bigint NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                            day date NOT NULL, source smallint NOT NULL, region text NOT NULL, queue text NOT NULL,
                            content jsonb NOT NULL, checked_at timestamptz NOT NULL, fetched_at timestamptz NOT NULL,
                            PRIMARY KEY(location_id,day)
                        );
                        INSERT INTO daily_plans(location_id,day,source,region,queue,content,checked_at,fetched_at)
                        SELECT location_id,day,source,region,queue,content,checked_at,fetched_at FROM schedule_versions
                        WHERE content->'schedule'->'available'='true'::jsonb AND content->'schedule'->>'date'=day::text;
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (16)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 17)"):
                    await conn.execute("""CREATE TABLE address_sources (
                        location_id bigint PRIMARY KEY REFERENCES locations(id) ON DELETE CASCADE,
                        address bytea NOT NULL, revision bigint NOT NULL DEFAULT 1,
                        state text, checked_at timestamptz, next_check timestamptz NOT NULL DEFAULT now());
                        ALTER TABLE notification_queue ADD COLUMN address_revision bigint;""")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (17)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 18)"):
                    await conn.execute("""ALTER TABLE recipients ADD COLUMN weekly_since timestamptz DEFAULT now();
                        UPDATE recipients SET weekly_since=NULL WHERE daily_since IS NULL AND monthly_since IS NULL AND yearly_since IS NULL;
                        ALTER TABLE notification_queue DROP CONSTRAINT notification_queue_report_kind_check;
                        ALTER TABLE notification_queue ADD CONSTRAINT notification_queue_report_kind_check
                            CHECK (report_kind IN ('day', 'week', 'month', 'year'));""")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (18)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 19)"):
                    await conn.execute("""ALTER TABLE locations ADD COLUMN emergency_notifications boolean NOT NULL DEFAULT true,
                            ADD COLUMN emergency_state boolean;
                        ALTER TABLE notification_queue ADD COLUMN emergency_alert boolean NOT NULL DEFAULT false;""")
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (19)")
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version = 20)"):
                    await conn.execute("""
                        ALTER TABLE observations DROP CONSTRAINT observations_source_check;
                        ALTER TABLE observations ADD CONSTRAINT observations_source_check
                            CHECK (source IN ('zabbix', 'homeassistant', 'snmp', 'ping'));
                        ALTER TABLE monitoring_sources DROP CONSTRAINT monitoring_sources_kind_check;
                        ALTER TABLE monitoring_sources ADD CONSTRAINT monitoring_sources_kind_check
                            CHECK (kind IN ('zabbix', 'homeassistant', 'snmp', 'ping'));
                    """)
                    await conn.execute("INSERT INTO schema_migrations(version) VALUES (20)")
    except BaseException:
        await pool.close()
        raise
    return pool


async def add_location(pool: asyncpg.Pool, owner_id: int, name: str) -> int:
    return await pool.fetchval('INSERT INTO locations(owner_id, name) VALUES($1, $2) RETURNING id', owner_id, name)


async def add_location_with_limit(pool, owner_id, name):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', -owner_id)
            allowed = await conn.fetchval("""SELECT $1=174100936 OR (
                EXISTS(SELECT 1 FROM users WHERE id=$1 AND approved) AND
                (SELECT count(*) FROM locations WHERE owner_id=$1) < GREATEST(
                    COALESCE((SELECT object_limit FROM users WHERE id=$1 AND approved),0), 1))""", owner_id)
            if not allowed:
                return None
            return await conn.fetchval('INSERT INTO locations(owner_id,name) VALUES($1,$2) RETURNING id', owner_id, name)


async def set_object_limit(pool, user_id, limit):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', -user_id)
            return await conn.execute('UPDATE users SET object_limit=$2 WHERE id=$1', user_id, limit) == 'UPDATE 1'


async def subscription_status(pool, user_id):
    return await pool.fetchrow("""SELECT u.object_limit, u.approved,
        (SELECT max(expires_at) FROM subscription_payments WHERE user_id=$1 AND NOT refunded) AS expires_at,
        (SELECT p.charge_id FROM subscription_payments p WHERE p.user_id=$1 AND p.first_payment
           AND p.payload=(SELECT q.payload FROM subscription_payments q WHERE q.user_id=$1 AND NOT q.refunded ORDER BY q.expires_at DESC LIMIT 1)
           LIMIT 1) AS charge_id
        FROM users u WHERE u.id=$1""", user_id)


async def has_donation(pool, user_id):
    return await pool.fetchval('SELECT EXISTS(SELECT 1 FROM subscription_payments WHERE user_id=$1 AND NOT refunded)', user_id)


async def create_subscription_invoice(pool, payload, user_id, amount):
    await pool.execute('INSERT INTO subscription_invoices(payload,user_id,amount) VALUES($1,$2,$3)', payload, user_id, amount)


async def valid_subscription_invoice(pool, payload, user_id, amount):
    return await pool.fetchval('SELECT EXISTS(SELECT 1 FROM subscription_invoices WHERE payload=$1 AND user_id=$2 AND amount=$3)', payload, user_id, amount)


async def reserve_subscription_checkout(pool, payload, user_id, amount):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', -user_id)
            eligible = await conn.fetchval("""SELECT
                EXISTS(SELECT 1 FROM users WHERE id=$1)
                AND NOT EXISTS(SELECT 1 FROM subscription_payments WHERE user_id=$1 AND NOT refunded AND expires_at>now())
                AND NOT EXISTS(SELECT 1 FROM subscription_invoices WHERE user_id=$1 AND reserved_at>now()-interval '10 minutes')""", user_id)
            if not eligible:
                return False
            return await conn.execute('UPDATE subscription_invoices SET reserved_at=now() WHERE payload=$1 AND user_id=$2 AND amount=$3', payload, user_id, amount) == 'UPDATE 1'


async def record_subscription_payment(pool, payload, user_id, amount, charge_id, expires_at, first):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', -user_id)
            return await conn.execute("""INSERT INTO subscription_payments(charge_id,payload,user_id,amount,expires_at,first_payment,refunded,admin_notice_delivered)
                SELECT $1,payload,user_id,amount,$5,$6,EXISTS(SELECT 1 FROM subscription_refunds WHERE charge_id=$1 AND user_id=$3),false
                FROM subscription_invoices WHERE payload=$2 AND user_id=$3 AND amount=$4
                ON CONFLICT(charge_id) DO NOTHING""", charge_id, payload, user_id, amount, expires_at, first) == 'INSERT 0 1'


async def refund_subscription_payment(pool, user_id, charge_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', -user_id)
            await conn.execute('INSERT INTO subscription_refunds(charge_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING', charge_id, user_id)
            return await conn.execute('UPDATE subscription_payments SET refunded=true WHERE user_id=$1 AND charge_id=$2', user_id, charge_id) == 'UPDATE 1'


async def list_locations(pool: asyncpg.Pool, owner_id: int) -> list[str]:
    return await pool.fetch("SELECT id, name FROM locations WHERE owner_id = $1 ORDER BY id", owner_id)


async def delete_location(pool, owner_id, location_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            return await conn.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner_id) == 'DELETE 1'


async def rename_location(pool, owner_id, location_id, name):
    return await pool.execute('UPDATE locations SET name=$3 WHERE id=$1 AND owner_id=$2', location_id, owner_id, name) == 'UPDATE 1'


async def set_schedule(pool, owner_id: int, location_id: int, source: int, region: str, queue: str) -> bool:
    result = await pool.execute("""UPDATE locations SET emergency_state=CASE WHEN (schedule_source,region,queue)
        IS DISTINCT FROM ($1::smallint,$2::text,$3::text) THEN NULL ELSE emergency_state END,
        schedule_source=$1, region=$2, queue=$3 WHERE id=$4 AND owner_id=$5""", source, region, queue, location_id, owner_id)
    return result == "UPDATE 1"


async def set_address_source(pool, owner_id, location_id, encrypted):
    result = await pool.execute("""INSERT INTO address_sources(location_id,address)
        SELECT id,$3 FROM locations WHERE id=$1 AND owner_id=$2
        ON CONFLICT(location_id) DO UPDATE SET address=EXCLUDED.address,
            revision=address_sources.revision+1,state=NULL,checked_at=NULL,next_check=now()""",
        location_id, owner_id, encrypted)
    return result in ('INSERT 0 1', 'UPDATE 1')


async def remove_address_source(pool, owner_id, location_id):
    return await pool.execute("""DELETE FROM address_sources a USING locations l
        WHERE a.location_id=l.id AND l.owner_id=$1 AND l.id=$2""", owner_id, location_id)


async def get_location(pool, owner_id: int, location_id: int):
    return await pool.fetchrow("SELECT name, schedule_source, region, queue, emergency_notifications FROM locations WHERE id=$1 AND owner_id=$2", location_id, owner_id)


async def toggle_emergency_notifications(pool, owner_id, location_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            result = await conn.fetchval('''UPDATE locations SET emergency_notifications=NOT emergency_notifications
                WHERE id=$1 AND owner_id=$2 RETURNING emergency_notifications''', location_id, owner_id)
            if result is False:
                await conn.execute('''UPDATE notification_queue SET abandoned=true WHERE location_id=$1
                    AND emergency_alert AND NOT delivered AND NOT abandoned''', location_id)
            return result


async def saved_schedule(pool, owner_id, location_id, day):
    return await pool.fetchrow("""
        SELECT s.content, s.fetched_at, s.checked_at FROM schedule_versions s JOIN locations l ON l.id=s.location_id
        WHERE s.location_id=$1 AND l.owner_id=$2 AND s.day=$3
          AND s.source=l.schedule_source AND s.region=l.region AND s.queue=l.queue
    """, location_id, owner_id, day)


async def saved_plans(pool, owner_id, location_id, first_day, last_day):
    return await pool.fetch("""SELECT p.day,p.content,p.fetched_at,p.checked_at,p.source,p.region,p.queue,
            COALESCE(s.content->'schedule'->'emergency'='true'::jsonb,false) AS latest_emergency,
            COALESCE(s.content->'schedule'->'available'='false'::jsonb,false) AS latest_unavailable
        FROM daily_plans p JOIN locations l ON l.id=p.location_id
        LEFT JOIN schedule_versions s ON s.location_id=p.location_id AND s.day=p.day
          AND s.source=p.source AND s.region=p.region AND s.queue=p.queue AND s.checked_at>=p.checked_at
        WHERE p.location_id=$1 AND l.owner_id=$2 AND p.day BETWEEN $3 AND $4
          AND (p.day<>(now() AT TIME ZONE 'Europe/Kyiv')::date OR
               (p.source=l.schedule_source AND p.region=l.region AND p.queue=l.queue)) ORDER BY p.day""",
        location_id, owner_id, first_day, last_day)


async def record_observation(pool, owner_id, location_id, event_key, source, raw_value, state, observed_at, valid_until):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", location_id)
            previous = await conn.fetchrow("SELECT state, source, observed_at, valid_until FROM observations WHERE location_id=$1 ORDER BY observed_at DESC LIMIT 1", location_id)
            result = await conn.execute("""
                INSERT INTO observations(location_id, event_key, source, raw_value, state, observed_at, valid_until)
                SELECT id, $3, $4, $5, $6, $7, $8 FROM locations WHERE id=$1 AND owner_id=$2
                ON CONFLICT (location_id, event_key) DO NOTHING
            """, location_id, owner_id, event_key, source, raw_value, state, observed_at, valid_until)
            if result != "INSERT 0 1":
                return False
            if previous and observed_at > previous['observed_at']:
                old = None
                if state in ('ON', 'OFF') and previous['source'] == source:
                    known = await conn.fetchrow("""SELECT o.state,o.source FROM observations o
                        WHERE o.location_id=$1 AND o.observed_at<$2 AND o.state IN ('ON','OFF')
                          AND o.observed_at >= COALESCE((SELECT created_at FROM monitoring_sources
                              WHERE location_id=$1 AND kind=$3), '-infinity'::timestamptz)
                        ORDER BY o.observed_at DESC LIMIT 1""", location_id, observed_at, source)
                    if known and known['source'] == source:
                        old = known['state']
                text = POWER_MESSAGES.get((old, state)) if old in ('ON', 'OFF') else None
                if text:
                    text = await power_alerts.outage_context(conn, location_id, observed_at, state, source)
                    logging.warning('Стан моніторингу об’єкта %s: %s → %s', location_id, old, state)
                    await conn.execute("""
                        INSERT INTO notification_queue(location_id,event_key,chat_id,text,actual_generation,next_attempt)
                        SELECT l.id, $2, r.chat_id, $4 || E'\\n📍 ' || l.name || E'\\n\\n' || $3,
                            r.actual_generation, now()
                        FROM locations l JOIN recipients r ON r.location_id=l.id
                        LEFT JOIN users u ON u.id=r.chat_id
                        LEFT JOIN users owner ON owner.id=l.owner_id
                        WHERE l.id=$1 AND r.actual_enabled AND (l.owner_id=174100936 OR owner.approved=true)
                          AND (r.chat_id < 0 OR r.chat_id=174100936 OR u.approved=true)
                        ON CONFLICT DO NOTHING
                    """, location_id, event_key, text, POWER_MESSAGES[(old, state)])
            return True


async def observation_history(pool, owner_id, location_id, start, end):
    return await pool.fetch("""
        SELECT o.event_key, o.source, o.state, o.observed_at, o.valid_until
        FROM observations o JOIN locations l ON l.id=o.location_id
        WHERE o.location_id=$1 AND l.owner_id=$2 AND o.observed_at < $4
          AND (o.observed_at >= $3 OR o.observed_at IN (
              SELECT observed_at FROM observations WHERE location_id=$1 AND observed_at < $3
              ORDER BY observed_at DESC LIMIT 2
          ))
        ORDER BY o.observed_at
    """, location_id, owner_id, start, end)


async def latest_observation(pool, owner_id, location_id):
    return await pool.fetchrow("""
        SELECT o.state, o.observed_at, o.valid_until FROM observations o
        JOIN locations l ON l.id=o.location_id
        WHERE o.location_id=$1 AND l.owner_id=$2 ORDER BY o.observed_at DESC LIMIT 1
    """, location_id, owner_id)


async def remember_user(pool, user_id, username):
    return await pool.fetchval("""INSERT INTO users(id, username) VALUES($1, $2)
        ON CONFLICT(id) DO UPDATE SET username=EXCLUDED.username RETURNING approved""", user_id, username)


async def approved(pool, user_id):
    return bool(await pool.fetchval("SELECT approved FROM users WHERE id=$1", user_id))


async def set_approval(pool, user_id, allowed):
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute("UPDATE users SET approved_at=CASE WHEN $2 AND NOT approved THEN now() WHEN NOT $2 THEN NULL ELSE approved_at END, approved=$2 WHERE id=$1", user_id, allowed)
            return result == "UPDATE 1"


async def add_user(pool, user_id, username=None):
    await pool.execute("""INSERT INTO users(id,username,approved,approved_at) VALUES($1,$2,true,now())
        ON CONFLICT(id) DO UPDATE SET username=COALESCE(EXCLUDED.username,users.username),
        approved_at=CASE WHEN users.approved THEN users.approved_at ELSE now() END, approved=true""", user_id, username)


async def users_by_username(pool, username):
    return await pool.fetch('SELECT id FROM users WHERE lower(username)=lower($1) ORDER BY id LIMIT 21', username)


async def approved_users(pool):
    return await pool.fetch("SELECT id, username FROM users WHERE approved=true ORDER BY id LIMIT 50")


async def all_locations(pool):
    return await pool.fetch("SELECT id, name, owner_id FROM locations ORDER BY id LIMIT 100")


async def add_recipient(pool, location_id, chat_id):
    return await pool.execute("""INSERT INTO recipients(location_id, chat_id)
        SELECT id, $2 FROM locations WHERE id=$1 ON CONFLICT DO NOTHING""", location_id, chat_id)


async def add_self_recipient(pool, owner_id, location_id):
    return await pool.execute("""INSERT INTO recipients(location_id,chat_id)
        SELECT l.id,l.owner_id FROM locations l LEFT JOIN users u ON u.id=l.owner_id
        WHERE l.id=$1 AND l.owner_id=$2 AND (l.owner_id=174100936 OR u.approved=true)
        ON CONFLICT DO NOTHING""", location_id, owner_id)


async def recipient_location(pool, location_id):
    return await pool.fetchrow("SELECT id, owner_id, name FROM locations WHERE id=$1", location_id)


async def list_recipients(pool, location_id):
    return await pool.fetch("SELECT chat_id, daily_since, weekly_since, monthly_since, yearly_since, schedule_updates, schedule_warnings, warning_minutes, actual_enabled FROM recipients WHERE location_id=$1 ORDER BY chat_id", location_id)


async def toggle_actual(pool, location_id, chat_id):
    return await pool.fetchrow("""UPDATE recipients SET actual_enabled=NOT actual_enabled, actual_generation=actual_generation+1
        WHERE location_id=$1 AND chat_id=$2 RETURNING actual_enabled""", location_id, chat_id)


async def toggle_report(pool, location_id, chat_id, kind):
    columns = {'day': 'daily_since', 'week': 'weekly_since', 'month': 'monthly_since', 'year': 'yearly_since'}
    column = columns[kind]
    return await pool.fetchrow(f"UPDATE recipients SET {column}=CASE WHEN {column} IS NULL THEN now() ELSE NULL END WHERE location_id=$1 AND chat_id=$2 RETURNING {column}", location_id, chat_id)


async def change_schedule_preference(pool, location_id, chat_id, preference):
    updates = {'updates': 'schedule_updates=NOT schedule_updates',
               'warnings': 'schedule_warnings=NOT schedule_warnings',
               '15': 'warning_minutes=15', '30': 'warning_minutes=30', '60': 'warning_minutes=60'}
    assignment = updates[preference]
    return await pool.fetchrow(f"UPDATE recipients SET {assignment}, schedule_generation=schedule_generation+1 WHERE location_id=$1 AND chat_id=$2 RETURNING chat_id", location_id, chat_id)


async def remove_recipient(pool, location_id, chat_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            removed = await conn.execute('DELETE FROM recipients WHERE location_id=$1 AND chat_id=$2', location_id, chat_id) == 'DELETE 1'
            if removed:
                await conn.execute('UPDATE notification_queue SET abandoned=true WHERE location_id=$1 AND chat_id=$2 AND NOT delivered AND NOT abandoned', location_id, chat_id)
            return removed


async def set_monitoring_source(pool, owner_id, location_id, kind, settings, secret):
    import json
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            row = await conn.fetchrow("""
                INSERT INTO monitoring_sources(location_id, kind, settings, secret)
                SELECT id, $3, $4::jsonb, $5 FROM locations WHERE id=$1 AND owner_id=$2
                ON CONFLICT(location_id) DO UPDATE SET kind=EXCLUDED.kind, settings=EXCLUDED.settings,
                    secret=EXCLUDED.secret, paused=false, revision=monitoring_sources.revision+1, created_at=now()
                RETURNING revision
            """, location_id, owner_id, kind, json.dumps(settings), secret)
            return row is not None


async def active_monitoring_sources(pool):
    return await pool.fetch("""
        SELECT s.location_id, s.kind, s.settings, s.secret, s.revision, s.created_at, l.owner_id
        FROM monitoring_sources s JOIN locations l ON l.id=s.location_id
        LEFT JOIN users u ON u.id=l.owner_id
        WHERE NOT s.paused AND (l.owner_id=174100936 OR u.approved=true)
    """)


async def monitoring_sources_exist(pool):
    return await pool.fetchval("SELECT EXISTS(SELECT 1 FROM monitoring_sources)")


async def encrypted_monitoring_sources_exist(pool):
    return await pool.fetchval("SELECT EXISTS(SELECT 1 FROM monitoring_sources WHERE kind <> 'ping')")


async def monitoring_source_status(pool, owner_id, location_id):
    return await pool.fetchrow('''SELECT s.kind, s.paused FROM monitoring_sources s JOIN locations l ON l.id=s.location_id
        WHERE l.id=$1 AND l.owner_id=$2''', location_id, owner_id)


async def pause_monitoring_source(pool, owner_id, location_id, paused):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            result = await conn.execute('''UPDATE monitoring_sources s SET paused=$3, revision=s.revision+1
                FROM locations l WHERE s.location_id=l.id AND l.id=$1 AND l.owner_id=$2 AND s.paused<>$3''',
                location_id, owner_id, paused)
            return result == 'UPDATE 1'


async def remove_monitoring_source(pool, owner_id, location_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock($1)', location_id)
            removed = await conn.execute("""DELETE FROM monitoring_sources s USING locations l
                WHERE s.location_id=l.id AND l.id=$1 AND l.owner_id=$2""", location_id, owner_id) == 'DELETE 1'
            return removed


async def latest_zabbix_events(pool, owner_id, location_id):
    return await pool.fetch("""SELECT e.event_at,e.value,c.host_id,c.trigger_id FROM zabbix_events e
        JOIN zabbix_event_cursors c ON c.location_id=e.location_id AND c.stream_key=e.stream_key
        JOIN locations l ON l.id=e.location_id WHERE e.location_id=$1 AND l.owner_id=$2
        ORDER BY e.event_at DESC,e.event_id DESC LIMIT 20""", location_id, owner_id)


async def latest_zabbix_item_history(pool, owner_id, location_id):
    return await pool.fetch("""SELECT h.clock,h.ns,h.value,c.host_id,c.item_id FROM zabbix_item_history h
        JOIN zabbix_item_cursors c USING(location_id,stream_key) JOIN locations l ON l.id=h.location_id
        WHERE h.location_id=$1 AND l.owner_id=$2 ORDER BY h.clock DESC,h.ns DESC LIMIT 20""", location_id, owner_id)
