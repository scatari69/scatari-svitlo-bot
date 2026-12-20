"""Deliver persisted notifications, retrying temporary Telegram failures."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from . import db, reports, schedule_alerts
from .monitoring import power_intervals
from .statistics import calculate


def warning_target_state(event_key):
    if ':warning:' not in event_key:
        return None
    parts = event_key.rsplit(':', 2)
    if len(parts) == 3 and parts[1] in ('ON', 'OFF') and parts[2].startswith('g') and parts[2][1:].isdigit():
        return parts[1]
    return None


async def deliver_one(pool, bot):
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("""
                SELECT q.id, q.chat_id, q.event_key, q.text, q.attempts, q.report_kind, q.report_due, q.image, l.name,
                       q.schedule_day, q.schedule_revision, q.schedule_deadline, q.address_revision, q.emergency_alert,
                       ((CASE WHEN q.emergency_alert THEN l.emergency_notifications ELSE r.schedule_updates AND r.schedule_generation=q.actual_generation END)
                           AND a.revision=q.address_revision) AS address_allowed,
                       (CASE WHEN q.emergency_alert THEN l.emergency_notifications WHEN q.schedule_deadline IS NULL THEN r.schedule_updates
                             ELSE r.schedule_warnings AND r.schedule_generation=q.schedule_recipient_generation END) AS schedule_allowed,
                       (s.revision=q.schedule_revision AND s.source=l.schedule_source AND s.region=l.region AND s.queue=l.queue) AS schedule_current,
                       (s.checked_at >= now()-interval '35 minutes') AS schedule_fresh,
                       (q.schedule_deadline <= now()) AS schedule_expired,
                       (q.schedule_day < (now() AT TIME ZONE 'Europe/Kyiv')::date) AS schedule_past,
                       (r.chat_id IS NOT NULL AND (q.chat_id < 0 OR q.chat_id=174100936 OR u.approved=true)) AS allowed,
                       (r.actual_enabled AND r.actual_generation=q.actual_generation) AS actual_allowed,
                       (l.owner_id=174100936 OR owner.approved=true) AS owner_allowed,
                       CASE WHEN o.valid_until > now() AND o.state IN ('ON', 'OFF') THEN o.state END AS actual_state,
                       CASE q.report_kind WHEN 'day' THEN r.daily_since WHEN 'week' THEN r.weekly_since WHEN 'month' THEN r.monthly_since WHEN 'year' THEN r.yearly_since END AS report_since
                FROM notification_queue q JOIN locations l ON l.id=q.location_id
                LEFT JOIN schedule_versions s ON s.location_id=q.location_id AND s.day=q.schedule_day
                LEFT JOIN address_sources a ON a.location_id=q.location_id
                LEFT JOIN recipients r ON r.location_id=q.location_id AND r.chat_id=q.chat_id
                LEFT JOIN users u ON u.id=q.chat_id LEFT JOIN users owner ON owner.id=l.owner_id
                LEFT JOIN LATERAL (
                    SELECT state, valid_until FROM observations
                    WHERE location_id=q.location_id
                    ORDER BY observed_at DESC LIMIT 1
                ) o ON true
                WHERE NOT q.delivered AND NOT q.abandoned AND q.next_attempt <= now()
                ORDER BY q.id FOR UPDATE OF q SKIP LOCKED LIMIT 1
            """)
            if not row:
                return False
            if (row['event_key'].startswith('connection:') or
                    row['text'].startswith(('⚠️ Стан електропостачання невідомий.', '🟢 Зв’язок відновлено.', '🔴 Зв’язок відновлено.')) or
                    not row['allowed'] or not row['owner_allowed'] or
                    (row['address_revision'] is not None and not row['address_allowed']) or
                    (not row['report_kind'] and not row['schedule_day'] and row['address_revision'] is None and not row['actual_allowed']) or
                    (row['report_kind'] and (not row['report_since'] or row['report_since'] > row['report_due'])) or
                    (row['schedule_day'] and (not row['schedule_current'] or not row['schedule_allowed'] or row['schedule_expired'] or row['schedule_past']))):
                await conn.execute("UPDATE notification_queue SET abandoned=true WHERE id=$1", row['id'])
                return True
            if row['schedule_day'] and not row['schedule_fresh']:
                await conn.execute("UPDATE notification_queue SET next_attempt=now()+interval '60 seconds' WHERE id=$1", row['id'])
                return True
            text = row['text'].replace('\n⚠️ Під час відсутності зв’язку стан міг змінитися.', '').replace(' (від останньої підтвердженої зміни)', '')
            if row['schedule_day'] and row['schedule_deadline'] is None and not row['emergency_alert']:
                before, marker, tomorrow = text.partition('\n\n📅 ЗАВТРА (')
                if marker and '\n⚪ Графік не опубліковано.' in tomorrow:
                    text = before
            image = row['image']
            if row['schedule_deadline'] and ':warning:' in row['event_key']:
                now = datetime.now(timezone.utc)
                target_state = warning_target_state(row['event_key'])
                if row['schedule_deadline'] <= now or (target_state and row['actual_state'] == target_state):
                    await conn.execute('UPDATE notification_queue SET abandoned=true WHERE id=$1', row['id'])
                    return True
                if target_state:
                    text = schedule_alerts.warning_message(row['name'], target_state, row['schedule_deadline'], now)
            if row['report_kind'] and image is None:
                start, end, boundaries, labels = reports.period(row['report_kind'], row['report_due'], previous=True)
                # The connection is already holding the job lock, so use it for the consistent read.
                location_id = await conn.fetchval('SELECT location_id FROM notification_queue WHERE id=$1', row['id'])
                owner_id = await conn.fetchval('SELECT owner_id FROM locations WHERE id=$1', location_id)
                intervals = await power_intervals(conn, owner_id, location_id, start, end)
                first_day = start.astimezone(reports.KYIV).date()
                if row['report_kind'] == 'day':
                    plan = await reports.saved_plan(conn, owner_id, location_id, first_day)
                elif row['report_kind'] in ('week', 'month'):
                    last_day = (end - timedelta(microseconds=1)).astimezone(reports.KYIV).date()
                    plan = await reports.saved_plans(conn, owner_id, location_id, first_day, last_day)
                else:
                    plan = None
                result, image = await asyncio.to_thread(lambda: (calculate(intervals, start, end), reports.chart(intervals, boundaries, labels, row['report_kind'], plan)))
                text = reports.summary(row['name'], row['report_kind'], start, end, result, intervals, datetime.now(timezone.utc))
                await conn.execute('UPDATE notification_queue SET text=$2, image=$3 WHERE id=$1', row['id'], text, image)
            try:
                if row['report_kind']:
                    await bot.send_photo(row['chat_id'], BufferedInputFile(bytes(image), filename='report.png'), caption=text)
                else:
                    await bot.send_message(row['chat_id'], text)
            except TelegramRetryAfter as exc:
                logging.warning('Telegram обмежив частоту доставки завдання %s; повтор через %s с', row['id'], exc.retry_after)
                await conn.execute("UPDATE notification_queue SET next_attempt=now()+$2*interval '1 second' WHERE id=$1", row['id'], exc.retry_after)
            except TelegramForbiddenError:
                logging.warning('Telegram відхилив доставку завдання %s: немає доступу', row['id'])
                await conn.execute("UPDATE notification_queue SET abandoned=true WHERE id=$1", row['id'])
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                logging.warning('Помилка доставки завдання %s; спроба %s', row['id'], row['attempts'] + 1)
                await conn.execute("""UPDATE notification_queue SET attempts=attempts+1,
                    abandoned=(attempts+1 >= 5), next_attempt=now()+interval '30 seconds' WHERE id=$1""", row['id'])
            else:
                await conn.execute("UPDATE notification_queue SET delivered=true WHERE id=$1", row['id'])
            return True


async def deliver_donation_one(pool, bot):
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("""SELECT p.charge_id,p.user_id,p.amount,u.username,u.approved
                FROM subscription_payments p LEFT JOIN users u ON u.id=p.user_id
                WHERE NOT p.admin_notice_delivered AND NOT p.admin_notice_abandoned AND NOT p.refunded
                  AND p.admin_notice_next<=now()
                ORDER BY p.admin_notice_next,p.charge_id FOR UPDATE OF p SKIP LOCKED LIMIT 1""")
            if not row:
                return False
            username = f" (@{row['username']})" if row['username'] else ''
            text = f"⭐ Отримано підтримку: {row['amount']} Stars.\nКористувач: {row['user_id']}{username}."
            markup = None
            if row['approved']:
                text += '\nДоступ уже надано.'
            else:
                text += '\nНадати користувачу доступ до бота?'
                markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='✅ Надати доступ', callback_data=f"adm:grant:{row['user_id']}")]])
            try:
                await bot.send_message(174100936, text, reply_markup=markup)
            except TelegramRetryAfter as exc:
                await conn.execute("UPDATE subscription_payments SET admin_notice_attempts=admin_notice_attempts+1, admin_notice_next=now()+$2*interval '1 second' WHERE charge_id=$1", row['charge_id'], exc.retry_after)
            except TelegramForbiddenError:
                logging.warning('Telegram відхилив повідомлення адміністратору про підтримку')
                await conn.execute('UPDATE subscription_payments SET admin_notice_attempts=admin_notice_attempts+1, admin_notice_abandoned=true WHERE charge_id=$1', row['charge_id'])
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                logging.warning('Не вдалося повідомити адміністратору про підтримку')
                await conn.execute("""UPDATE subscription_payments SET admin_notice_attempts=admin_notice_attempts+1,
                    admin_notice_next=now()+interval '30 seconds' WHERE charge_id=$1""", row['charge_id'])
            else:
                await conn.execute('UPDATE subscription_payments SET admin_notice_delivered=true WHERE charge_id=$1', row['charge_id'])
            return True


async def run(pool, bot):
    while True:
        donation_sent = await deliver_donation_one(pool, bot)
        if not await deliver_one(pool, bot) and not donation_sent:
            await asyncio.sleep(2)
