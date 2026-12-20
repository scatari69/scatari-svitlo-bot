import os
import unittest

from svitlo_bot import db


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is not set")
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_donation_notification_is_queued_once_and_retried(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.notifications import deliver_donation_one
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, payload, charge = 100025, 'test_donation_100025', 'donation_charge_100025'
        try:
            await db.remember_user(pool, owner, 'donor')
            await db.create_subscription_invoice(pool, payload, owner, 69)
            expiry = datetime.now(timezone.utc) + timedelta(days=30)
            self.assertTrue(await db.record_subscription_payment(pool, payload, owner, 69, charge, expiry, True))
            self.assertFalse(await db.record_subscription_payment(pool, payload, owner, 69, charge, expiry, True))
            bot = AsyncMock()
            bot.send_message.side_effect = OSError('offline')
            self.assertTrue(await deliver_donation_one(pool, bot))
            self.assertEqual(await pool.fetchval('SELECT admin_notice_attempts FROM subscription_payments WHERE charge_id=$1', charge), 1)
            await pool.execute('UPDATE subscription_payments SET admin_notice_next=now() WHERE charge_id=$1', charge)
            bot.send_message.side_effect = None
            self.assertTrue(await deliver_donation_one(pool, bot))
            args = bot.send_message.await_args
            self.assertEqual(args.args[0], 174100936)
            self.assertIn('69 Stars', args.args[1])
            self.assertEqual(args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data, f'adm:grant:{owner}')
            self.assertFalse(await deliver_donation_one(pool, bot))
            await db.set_approval(pool, owner, True)
            await db.create_subscription_invoice(pool, 'second_donation_100025', owner, 69)
            await db.record_subscription_payment(pool, 'second_donation_100025', owner, 69, 'second_charge_100025', expiry, True)
            self.assertTrue(await deliver_donation_one(pool, bot))
            self.assertIn('Доступ уже надано', bot.send_message.await_args.args[1])
            self.assertIsNone(bot.send_message.await_args.kwargs['reply_markup'])
        finally:
            await pool.execute('DELETE FROM subscription_payments WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM subscription_invoices WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_admin_adds_unknown_user_and_preserves_existing_grants(self):
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 100022
        try:
            await db.add_user(pool, owner)
            self.assertTrue(await db.approved(pool, owner))
            await db.set_object_limit(pool, owner, 3)
            before = await pool.fetchval('SELECT approved_at FROM users WHERE id=$1', owner)
            await db.add_user(pool, owner, 'new_name')
            row = await pool.fetchrow('SELECT username,object_limit,approved_at FROM users WHERE id=$1', owner)
            self.assertEqual((row['username'], row['object_limit'], row['approved_at']), ('new_name', 3, before))
            self.assertEqual([row['id'] for row in await db.users_by_username(pool, 'NEW_NAME')], [owner])
            await db.set_approval(pool, owner, False)
            await db.add_user(pool, owner)
            self.assertTrue(await db.approved(pool, owner))
        finally:
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_subscription_can_be_paid_before_administrator_approval(self):
        from datetime import datetime, timedelta, timezone
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, payload = 100024, 'test_preapproval_100024'
        try:
            await db.remember_user(pool, owner, 'visitor')
            await db.create_subscription_invoice(pool, payload, owner, 69)
            self.assertTrue(await db.reserve_subscription_checkout(pool, payload, owner, 69))
            expiry = datetime.now(timezone.utc) + timedelta(days=30)
            await db.record_subscription_payment(pool, payload, owner, 69, 'preapproval_charge', expiry, True)
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Дім'))
            await db.set_approval(pool, owner, True)
            self.assertIsNotNone(await db.add_location_with_limit(pool, owner, 'Дім'))
        finally:
            await pool.execute('DELETE FROM locations WHERE owner_id=$1', owner)
            await pool.execute('DELETE FROM subscription_payments WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM subscription_invoices WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_object_limit_is_independent_of_donations(self):
        import asyncio
        from datetime import datetime, timedelta, timezone
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, payload = 100021, 'test_subscription_100021'
        try:
            await db.remember_user(pool, owner, 'subscriber')
            await db.set_approval(pool, owner, True)
            results = await asyncio.gather(db.add_location_with_limit(pool, owner, 'Один'), db.add_location_with_limit(pool, owner, 'Два'))
            self.assertEqual(sum(value is not None for value in results), 1)
            await db.create_subscription_invoice(pool, payload, owner, 69)
            self.assertFalse(await db.reserve_subscription_checkout(pool, payload, owner, 1))
            self.assertTrue(await db.reserve_subscription_checkout(pool, payload, owner, 69))
            self.assertFalse(await db.reserve_subscription_checkout(pool, payload, owner, 69))
            expiry = datetime.now(timezone.utc) + timedelta(days=30)
            self.assertTrue(await db.record_subscription_payment(pool, payload, owner, 69, 'charge_100021', expiry, True))
            self.assertFalse(await db.record_subscription_payment(pool, payload, owner, 69, 'charge_100021', expiry, True))
            self.assertFalse(await db.refund_subscription_payment(pool, owner, 'early_refund_100021'))
            self.assertTrue(await db.record_subscription_payment(pool, payload, owner, 69, 'early_refund_100021', expiry, False))
            self.assertTrue(await pool.fetchval("SELECT refunded FROM subscription_payments WHERE charge_id='early_refund_100021'"))
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Додатковий'))
            self.assertTrue(await db.set_object_limit(pool, owner, 2))
            self.assertIsNotNone(await db.add_location_with_limit(pool, owner, 'Другий'))
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Третій'))
            self.assertTrue(await db.refund_subscription_payment(pool, owner, 'charge_100021'))
            await db.set_object_limit(pool, owner, 0)
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Третій'))
            self.assertEqual(len(await db.list_locations(pool, owner)), 2)
            await pool.execute('DELETE FROM locations WHERE owner_id=$1', owner)
            self.assertIsNotNone(await db.add_location_with_limit(pool, owner, 'Після повернення'))
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Другий після повернення'))
            await db.set_object_limit(pool, owner, 3)
            await db.set_approval(pool, owner, False)
            self.assertIsNone(await db.add_location_with_limit(pool, owner, 'Доступ відкликано'))
        finally:
            await pool.execute('DELETE FROM locations WHERE owner_id=$1', owner)
            await pool.execute('DELETE FROM subscription_refunds WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM subscription_payments WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM subscription_invoices WHERE user_id=$1', owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_delete_location_checks_owner_and_removes_history(self):
        from datetime import datetime, timedelta, timezone
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 100020
        location_id = None
        try:
            location_id = await db.add_location(pool, owner, 'Будинок')
            now = datetime.now(timezone.utc)
            await db.record_observation(pool, owner, location_id, 'test', 'zabbix', '1', 'ON', now, now + timedelta(minutes=1))
            await db.add_recipient(pool, location_id, owner)
            self.assertFalse(await db.delete_location(pool, owner + 1, location_id))
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM observations WHERE location_id=$1', location_id), 1)
            self.assertTrue(await db.delete_location(pool, owner, location_id))
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM observations WHERE location_id=$1', location_id), 0)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM recipients WHERE location_id=$1', location_id), 0)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.close()

    async def test_connection_timeout_and_recovery_notifications(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.monitoring import power_intervals
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.statistics import calculate
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100023, None
        try:
            await db.remember_user(pool, owner, 'connection_owner')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            start = datetime.now(timezone.utc) - timedelta(minutes=4)
            async def observe(key, state, seconds):
                instant = start + timedelta(seconds=seconds)
                await db.record_observation(pool, owner, location_id, key, 'zabbix', '', state, instant,
                                            instant + timedelta(seconds=1 if state == 'UNKNOWN' else 120))
            await observe('on', 'ON', 0)
            await pool.execute("""INSERT INTO notification_queue(location_id,event_key,chat_id,text,actual_generation)
                SELECT location_id,'connection:old',chat_id,'⚠️ Стан електропостачання невідомий.',actual_generation
                FROM recipients WHERE location_id=$1""", location_id)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_not_awaited()
            self.assertTrue(await pool.fetchval("SELECT abandoned FROM notification_queue WHERE location_id=$1 AND event_key='connection:old'", location_id))
            await observe('restart', 'UNKNOWN', 60)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND NOT abandoned', location_id), 0)
            await observe('same', 'ON', 90)
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM notification_queue WHERE location_id=$1 AND event_key='same'", location_id), 0)
            intervals = await power_intervals(pool, owner, location_id, start, start + timedelta(seconds=100))
            self.assertEqual(calculate(intervals, start, start + timedelta(seconds=100)).unknown, timedelta(seconds=30))
            await observe('lost_again', 'UNKNOWN', 100)
            await observe('changed', 'OFF', 120)
            self.assertIn('Електропостачання зникло', await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='changed'", location_id))
            await pool.execute("UPDATE notification_queue SET text=text || $2 WHERE location_id=$1 AND event_key='changed'", location_id,
                               '\n⚠️ Під час відсутності зв’язку стан міг змінитися.')
            self.assertTrue(await deliver_one(pool, bot))
            self.assertNotIn('Під час відсутності зв’язку', bot.send_message.await_args.args[1])
            await observe('long_loss', 'UNKNOWN', 130)
            await observe('long_recovered', 'OFF', 230)
            self.assertFalse(await deliver_one(pool, bot))
            await observe('expiry_changed', 'ON', 400)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 2)
            self.assertIn('Електропостачання відновлено', bot.send_message.await_args.args[1])
            self.assertNotIn('Під час відсутності зв’язку', bot.send_message.await_args.args[1])
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_power_duration_retains_pre_restart_observation_without_filling_gap(self):
        from datetime import datetime, timedelta, timezone
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100028, None
        try:
            await db.remember_user(pool, owner, 'restart_counter')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            start = datetime.now(timezone.utc) - timedelta(minutes=10)
            for key, state, seconds in [('off', 'OFF', 0), ('on', 'ON', 30),
                                        ('restart', 'UNKNOWN', 90), ('resume', 'ON', 120), ('off_again', 'OFF', 180)]:
                instant = start + timedelta(seconds=seconds)
                await db.record_observation(pool, owner, location_id, key, 'zabbix', '', state, instant,
                                            instant + timedelta(seconds=120))
            text = await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='off_again'", location_id)
            self.assertIn('Світло було: 2 хв', text)
            self.assertNotIn('щонайменше: 1 хв', text)
            self.assertNotIn('Під час відсутності зв’язку', text)
            for key, state, seconds in [('restart_again', 'UNKNOWN', 240), ('resume_off', 'OFF', 270), ('on_again', 'ON', 330)]:
                instant = start + timedelta(seconds=seconds)
                await db.record_observation(pool, owner, location_id, key, 'zabbix', '', state, instant,
                                            instant + timedelta(seconds=120))
            text = await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='on_again'", location_id)
            self.assertIn('Світла не було: 2 хв', text)
            self.assertNotIn('щонайменше: 1 хв', text)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_source_reconfiguration_does_not_reuse_previous_state(self):
        from datetime import datetime, timedelta, timezone
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100030, None
        try:
            await db.remember_user(pool, owner, 'source_boundary')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            start = datetime.now(timezone.utc) - timedelta(minutes=3)
            await db.record_observation(pool, owner, location_id, 'before', 'zabbix', '', 'ON', start, start + timedelta(minutes=2))
            await db.set_monitoring_source(pool, owner, location_id, 'zabbix', {}, b'encrypted')
            await pool.execute('UPDATE monitoring_sources SET created_at=$2 WHERE location_id=$1', location_id, start + timedelta(seconds=20))
            for key, state, seconds in [('switch', 'UNKNOWN', 30), ('first', 'OFF', 40), ('later', 'ON', 50)]:
                instant = start + timedelta(seconds=seconds)
                await db.record_observation(pool, owner, location_id, key, 'zabbix', '', state, instant, instant + timedelta(minutes=2))
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM notification_queue WHERE location_id=$1 AND event_key='first'", location_id), 0)
            self.assertIn('Електропостачання відновлено', await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='later'", location_id))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_address_alert_is_private_and_invalidated_on_removal(self):
        import asyncio
        import json
        from unittest.mock import AsyncMock, patch
        from cryptography.fernet import Fernet
        from svitlo_bot import dtek_address
        from svitlo_bot.notifications import deliver_one
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100029, None
        cipher = Fernet(Fernet.generate_key())
        try:
            await db.remember_user(pool, owner, 'address_test')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Секретна вулиця 77')
            await db.add_self_recipient(pool, owner, location_id)
            encrypted = cipher.encrypt(json.dumps({'city': 'Таємне', 'street': 'Секретна вулиця', 'house': '77'}).encode())
            self.assertFalse(await db.set_address_source(pool, owner + 1, location_id, encrypted))
            self.assertTrue(await db.set_address_source(pool, owner, location_id, encrypted))
            with patch.object(dtek_address, 'lookup', AsyncMock(return_value={'kind': 'emergency', 'end': None})), \
                    patch.object(dtek_address.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await dtek_address.run(pool, None, cipher)
            row = await pool.fetchrow("SELECT text FROM notification_queue WHERE location_id=$1 AND address_revision IS NOT NULL", location_id)
            self.assertIsNotNone(row)
            self.assertNotIn('Секретна', row['text'])
            self.assertNotIn('77', row['text'])
            self.assertNotIn('Таємне', row['text'])
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_awaited_once()
            await db.set_address_source(pool, owner, location_id, encrypted)
            self.assertFalse(await db.toggle_emergency_notifications(pool, owner, location_id))
            with patch.object(dtek_address, 'lookup', AsyncMock(return_value={'kind': 'emergency', 'end': None})), \
                    patch.object(dtek_address.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await dtek_address.run(pool, None, cipher)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1', location_id), 1)
            self.assertTrue(await db.toggle_emergency_notifications(pool, owner, location_id))
            await db.set_address_source(pool, owner, location_id, encrypted)
            with patch.object(dtek_address, 'lookup', AsyncMock(return_value={'kind': 'emergency', 'end': None})), \
                    patch.object(dtek_address.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await dtek_address.run(pool, None, cipher)
            self.assertEqual(await db.remove_address_source(pool, owner + 1, location_id), 'DELETE 0')
            await db.remove_address_source(pool, owner, location_id)
            bot.reset_mock()
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_not_awaited()
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_saved_plan_is_scoped_to_owner_and_current_source(self):
        import json
        from datetime import datetime, timezone
        from svitlo_bot import reports
        from svitlo_bot.statistics import KYIV
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100026, None
        try:
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.set_schedule(pool, owner, location_id, 3, 'kyiv:operator', '1.1')
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date()
            result = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': {'00:00': 'OFF'}}
            await pool.execute("""INSERT INTO daily_plans(location_id,day,source,region,queue,content,checked_at,fetched_at)
                VALUES($1,$2,3,'kyiv:operator','1.1',$3::jsonb,$4,$4)""", location_id, day, json.dumps({'schedule': result}), now)
            plan = await reports.saved_plan(pool, owner, location_id, day)
            self.assertEqual(plan['schedule']['slots']['00:00'], 'OFF')
            self.assertIsNone(await reports.saved_plan(pool, owner + 1, location_id, day))
            await db.set_schedule(pool, owner, location_id, 1, 'other', '1.1')
            self.assertIsNone(await reports.saved_plan(pool, owner, location_id, day))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.close()

    async def test_last_valid_daily_plan_survives_unavailable_response(self):
        from datetime import datetime, timedelta, timezone
        from svitlo_bot import reports
        from svitlo_bot.schedule_alerts import _update_day
        from svitlo_bot.statistics import KYIV
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100027, None
        try:
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.set_schedule(pool, owner, location_id, 3, 'kyiv:operator', '1.1')
            location = await pool.fetchrow('SELECT * FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date()
            valid = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': {'00:00': 'OFF'}}
            unavailable = {'date': day.isoformat(), 'available': False, 'emergency': True, 'slots': {}}
            async with pool.acquire() as conn:
                await _update_day(conn, location, day, valid, None, now, now, now)
                later = now + timedelta(minutes=1)
                await _update_day(conn, location, day, unavailable, None, later, later, later)
            plan = await reports.saved_plan(pool, owner, location_id, day)
            self.assertEqual(plan['schedule']['slots'], {'00:00': 'OFF'})
            self.assertTrue(plan['latest_emergency'])
            self.assertTrue(plan['latest_unavailable'])
            self.assertEqual(plan['checked_at'], now)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.close()

    async def test_outage_message_uses_local_history_and_schedule(self):
        import json
        from datetime import datetime, time, timedelta, timezone
        from svitlo_bot.statistics import KYIV

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100019, None
        try:
            await db.remember_user(pool, owner, 'outage_test')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Будинок')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date()
            instant = datetime.combine(day, time(12, 15), KYIV).astimezone(timezone.utc)
            slots = {f'{hour:02d}:{minute:02d}': 'OFF' if 12 <= hour < 14 else 'ON'
                     for hour in range(24) for minute in (0, 30)}
            content = json.dumps({'schedule': {'available': True, 'emergency': False, 'slots': slots}})
            await pool.execute('''INSERT INTO schedule_versions
                (location_id,day,source,region,queue,fingerprint,revision,content,checked_at,fetched_at)
                VALUES($1,$2,1,'kyiv','1.1','test',1,$3::jsonb,$4,$4)''', location_id, day, content, now)
            start = instant - timedelta(minutes=27)
            await db.record_observation(pool, owner, location_id, 'off-before', 'homeassistant', '', 'OFF', start - timedelta(minutes=30), start)
            await db.record_observation(pool, owner, location_id, 'on', 'homeassistant', '', 'ON', start, instant + timedelta(minutes=1))
            await db.record_observation(pool, owner, location_id, 'off', 'homeassistant', '', 'OFF', instant, instant + timedelta(minutes=1))
            text = await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='off'", location_id)
            self.assertTrue(text.startswith('🔴 Електропостачання зникло.\n📍 Будинок\n\n🕑 Світло було: 27 хв'))
            self.assertIn('Світло було: 27 хв', text)
            self.assertIn('⚠️ Планове відключення відповідає графіку', text)
            self.assertIn('🟢 14:00–24:00', text)
            self.assertIn('📍 Будинок', text)
            restored_at = instant + timedelta(minutes=27)
            await pool.execute("UPDATE observations SET valid_until=$1 WHERE location_id=$2 AND event_key='off'", restored_at, location_id)
            await db.record_observation(pool, owner, location_id, 'restored', 'homeassistant', '', 'ON', restored_at, restored_at + timedelta(minutes=1))
            text = await pool.fetchval("SELECT text FROM notification_queue WHERE location_id=$1 AND event_key='restored'", location_id)
            self.assertTrue(text.startswith('🟢 Електропостачання відновлено.\n📍 Будинок\n\n🕑 Світла не було: 27 хв'))
            self.assertIn('⚠️ Включення не відповідає графіку.', text)
            self.assertIn('📅 Наступне вимкнення:', text)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_migrations_and_owner_isolation(self):
        dsn = os.environ["TEST_DATABASE_URL"]
        pool = await db.connect(dsn)
        try:
            await db.add_location(pool, 100001, "Тестова квартира")
            row = (await db.list_locations(pool, 100001))[-1]
            self.assertFalse(await db.list_recipients(pool, row['id']))
            await db.add_self_recipient(pool, 100002, row['id'])
            self.assertFalse(await db.list_recipients(pool, row['id']))
            self.assertTrue(await db.set_schedule(pool, 100001, row["id"], 1, "kyiv", "1.1"))
            self.assertFalse(await db.set_schedule(pool, 100002, row["id"], 2, "other", "2.1"))
            self.assertIsNone(await db.get_location(pool, 100002, row["id"]))
            self.assertFalse(await db.rename_location(pool, 100002, row['id'], 'Чужа назва'))
            self.assertTrue(await db.rename_location(pool, 100001, row['id'], 'Нова назва'))
            location_id = row["id"]
        finally:
            await pool.close()
        pool = await db.connect(dsn)
        try:
            row = await db.get_location(pool, 100001, location_id)
            self.assertEqual((row["name"], row["schedule_source"], row["region"], row["queue"]),
                             ("Нова назва", 1, "kyiv", "1.1"))
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM schema_migrations"), 19)
        finally:
            await pool.execute("DELETE FROM locations WHERE id=$1 AND owner_id=$2", location_id, 100001)
            await pool.close()

    async def test_observations_deduplicate_and_sort_late_events(self):
        from datetime import datetime, timedelta, timezone
        from svitlo_bot.monitoring import intervals_from_observations
        from svitlo_bot.statistics import calculate

        pool = await db.connect(os.environ["TEST_DATABASE_URL"])
        location_id = None
        try:
            await db.add_location(pool, 100001, "Тест подій")
            location_id = (await db.list_locations(pool, 100001))[-1]["id"]
            start = datetime(2026, 1, 1, tzinfo=timezone.utc)
            hour = timedelta(hours=1)
            async def insert(key, state, when):
                return await db.record_observation(pool, 100001, location_id, key, "homeassistant", state, state, when, when + hour)
            self.assertTrue(await insert("late", "OFF", start + hour))
            self.assertTrue(await insert("first", "ON", start))
            self.assertFalse(await insert("first", "ON", start))
            self.assertFalse(await db.record_observation(pool, 100002, location_id, "foreign", "snmp", "1", "ON", start + 2*hour, start + 3*hour))
            rows = await db.observation_history(pool, 100001, location_id, start, start + 3*hour)
            result = calculate(intervals_from_observations(rows), start, start + 3*hour)
            self.assertEqual((result.on, result.off, result.unknown, result.outages), (hour, hour, hour, 1))
            # The observation before the requested period determines a transition at its boundary.
            boundary_rows = await db.observation_history(pool, 100001, location_id, start + hour, start + 3*hour)
            boundary = calculate(intervals_from_observations(boundary_rows), start + hour, start + 3*hour)
            self.assertEqual((boundary.off, boundary.unknown, boundary.outages), (hour, hour, 1))
            self.assertFalse(await db.observation_history(pool, 100002, location_id, start, start + 3*hour))
        finally:
            if location_id is not None:
                await pool.execute("DELETE FROM locations WHERE id=$1 AND owner_id=$2", location_id, 100001)
            await pool.close()

    async def test_approval_and_notification_delivery(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.notifications import deliver_one

        pool = await db.connect(os.environ["TEST_DATABASE_URL"])
        location_id = None
        owner = 100003
        chat = -10012345
        try:
            self.assertFalse(await db.remember_user(pool, owner, "test"))
            self.assertTrue(await db.set_approval(pool, owner, True))
            await db.add_location(pool, owner, "Тест сповіщень")
            location_id = (await db.list_locations(pool, owner))[-1]["id"]
            self.assertFalse(await db.list_recipients(pool, location_id))
            await db.add_self_recipient(pool, owner, location_id)
            await db.add_recipient(pool, location_id, chat)
            now = datetime.now(timezone.utc)
            await db.record_observation(pool, owner, location_id, "one", "homeassistant", "grid", "ON", now, now + timedelta(minutes=3))
            await db.record_observation(pool, owner, location_id, "two", "homeassistant", "not_connected", "OFF", now + timedelta(seconds=1), now + timedelta(minutes=3))
            rows = await pool.fetch("SELECT chat_id, text FROM notification_queue WHERE location_id=$1 ORDER BY chat_id", location_id)
            self.assertEqual({r['chat_id'] for r in rows}, {owner, chat})
            self.assertTrue(all("зникло" in r['text'] for r in rows))
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 2)
            await db.record_observation(pool, owner, location_id, "three", "homeassistant", "grid", "ON", now + timedelta(seconds=2), now + timedelta(minutes=3))
            await db.remove_recipient(pool, location_id, chat)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertFalse(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 3)
            await db.add_recipient(pool, location_id, chat)
            self.assertFalse(await deliver_one(pool, bot))
            await db.set_approval(pool, owner, False)
            await db.record_observation(pool, owner, location_id, "four", "homeassistant", "not_connected", "OFF", now + timedelta(seconds=3), now + timedelta(minutes=3))
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM notification_queue WHERE location_id=$1", location_id), 4)
        finally:
            if location_id is not None:
                await pool.execute("DELETE FROM locations WHERE id=$1 AND owner_id=$2", location_id, owner)
            await pool.execute("DELETE FROM users WHERE id=$1", owner)
            await pool.close()

    async def test_monitoring_configuration_is_per_owner_and_encrypted(self):
        from cryptography.fernet import Fernet
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        location_id = None
        owner = 100004
        try:
            await db.remember_user(pool, owner, 'owner')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Об’єкт')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            cipher = Fernet(Fernet.generate_key())
            encrypted = cipher.encrypt(b'secret-token')
            self.assertFalse(await db.set_monitoring_source(pool, owner + 1, location_id, 'zabbix', {'url': 'https://test.invalid'}, encrypted))
            self.assertTrue(await db.set_monitoring_source(pool, owner, location_id, 'zabbix', {'url': 'https://test.invalid'}, encrypted))
            row = (await db.active_monitoring_sources(pool))[-1]
            self.assertNotIn(b'secret-token', bytes(row['secret']))
            self.assertEqual(cipher.decrypt(bytes(row['secret'])), b'secret-token')
            self.assertEqual(row['revision'], 1)
            await db.set_monitoring_source(pool, owner, location_id, 'zabbix', {'url': 'https://test.invalid'}, encrypted)
            self.assertEqual((await db.active_monitoring_sources(pool))[-1]['revision'], 2)
            self.assertFalse(await db.pause_monitoring_source(pool, owner + 1, location_id, True))
            self.assertTrue(await db.pause_monitoring_source(pool, owner, location_id, True))
            self.assertFalse(any(item['location_id'] == location_id for item in await db.active_monitoring_sources(pool)))
            self.assertTrue((await db.monitoring_source_status(pool, owner, location_id))['paused'])
            self.assertTrue(await db.pause_monitoring_source(pool, owner, location_id, False))
            resumed = next(item for item in await db.active_monitoring_sources(pool) if item['location_id'] == location_id)
            self.assertEqual(bytes(resumed['secret']), encrypted)
            self.assertFalse(await db.remove_monitoring_source(pool, owner + 1, location_id))
            await db.set_approval(pool, owner, False)
            self.assertFalse(any(item['location_id'] == location_id for item in await db.active_monitoring_sources(pool)))
            self.assertTrue(await db.remove_monitoring_source(pool, owner, location_id))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_actual_notifications_can_be_disabled_per_recipient(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot import diagnostics

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, chat, location_id = 100009, -10054321, None
        try:
            await db.remember_user(pool, owner, 'owner')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Тест')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await db.add_recipient(pool, location_id, chat)
            now = datetime.now(timezone.utc)
            async def observe(key, state, offset):
                when = now + timedelta(seconds=offset)
                await db.record_observation(pool, owner, location_id, key, 'snmp', '', state, when, when + timedelta(minutes=2))
            await observe('first', 'ON', 0)
            await observe('second', 'OFF', 1)
            self.assertGreaterEqual((await diagnostics.snapshot(pool))['due'], 2)
            await db.toggle_actual(pool, location_id, chat)
            await db.toggle_actual(pool, location_id, chat)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 1)
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE location_id=$1 AND chat_id=$2', location_id, chat))
            await db.toggle_actual(pool, location_id, chat)
            await observe('third', 'ON', 2)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND chat_id=$2', location_id, chat), 1)
            await db.toggle_actual(pool, location_id, chat)
            await observe('fourth', 'OFF', 3)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND chat_id=$2', location_id, chat), 2)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_switch_between_personal_source_types_stops_old_worker(self):
        import asyncio
        import json
        from unittest.mock import patch
        from cryptography.fernet import Fernet
        from svitlo_bot import source_manager

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 100006
        location_id = None
        manager = None
        starts, stops = [], []
        def worker(kind):
            async def run(*args, **kwargs):
                starts.append(kind)
                try:
                    await asyncio.Event().wait()
                finally:
                    stops.append(kind)
            return run
        async def wait_for(condition):
            for _ in range(200):
                if condition():
                    return
                await asyncio.sleep(.01)
            self.fail('source manager did not update')
        try:
            await db.remember_user(pool, owner, 'owner')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Дім')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            cipher = Fernet(Fernet.generate_key())
            configs = [
                ('zabbix', {'url': 'https://example.test', 'host_id': '1', 'mode': 'trigger', 'target_id': '2', 'on_value': '0', 'off_value': '1'}, 'token'),
                ('homeassistant', {'url': 'https://example.test', 'entity_id': 'sensor.test', 'on_value': 'on', 'off_value': 'off'}, 'token'),
                ('snmp', {'host': 'router.example', 'index': 3, 'description': 'WAN', 'name': 'eth0'}, json.dumps({'version': '2c', 'community': 'test'})),
            ]
            with patch('svitlo_bot.source_manager.zabbix_worker.run', worker('zabbix')), patch('svitlo_bot.source_manager.ha_worker.run', worker('homeassistant')), patch('svitlo_bot.source_manager.snmp_worker.run', worker('snmp')):
                manager = asyncio.create_task(source_manager.run(pool, None, cipher, [], interval=.01, ha_session=None))
                for kind, settings, secret in configs:
                    await db.set_monitoring_source(pool, owner, location_id, kind, settings, cipher.encrypt(secret.encode()))
                    await wait_for(lambda: kind in starts)
                self.assertEqual(starts, ['zabbix', 'homeassistant', 'snmp'])
                self.assertEqual(stops, ['zabbix', 'homeassistant'])
                await db.pause_monitoring_source(pool, owner, location_id, True)
                await wait_for(lambda: stops.count('snmp') == 1)
                row = await db.latest_observation(pool, owner, location_id)
                self.assertEqual(row['state'], 'UNKNOWN')
                await db.pause_monitoring_source(pool, owner, location_id, False)
                await wait_for(lambda: starts.count('snmp') == 2)
                await db.remove_monitoring_source(pool, owner, location_id)
                await wait_for(lambda: stops.count('snmp') == 2)
                row = await db.latest_observation(pool, owner, location_id)
                self.assertEqual(row['state'], 'UNKNOWN')
        finally:
            if manager is not None:
                manager.cancel()
                await asyncio.gather(manager, return_exceptions=True)
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_weekly_report_schedule_delivery_and_subscription(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot import report_scheduler
        from svitlo_bot.notifications import deliver_one
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100031, None
        start = datetime(2026, 11, 30, 7, 59, tzinfo=timezone.utc)
        due = start + timedelta(minutes=1)
        try:
            await db.remember_user(pool, owner, 'weekly_test')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            await pool.execute('UPDATE users SET approved_at=$2 WHERE id=$1', owner, start - timedelta(days=1))
            await pool.execute('UPDATE recipients SET daily_since=NULL,weekly_since=$2,monthly_since=NULL,yearly_since=NULL WHERE location_id=$1', location_id, start - timedelta(days=1))
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", start)
            self.assertEqual(await report_scheduler.schedule(pool, due), 1)
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", start)
            self.assertEqual(await report_scheduler.schedule(pool, due), 0)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            caption = bot.send_photo.await_args.kwargs['caption']
            self.assertIn('23.11.2026 00:00 – 30.11.2026 00:00', caption)
            self.assertIn('Немає даних', caption)
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM notification_queue WHERE location_id=$1 AND report_kind='week' AND delivered AND image IS NOT NULL", location_id), 1)
            await db.toggle_report(pool, location_id, owner, 'week')
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", start + timedelta(days=7))
            self.assertEqual(await report_scheduler.schedule(pool, due + timedelta(days=7)), 0)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.execute("UPDATE scheduler_state SET last_check=now() WHERE name='reports'")
            await pool.close()

    async def test_missed_reports_are_queued_once_and_delivered_with_images(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import AsyncMock
        from svitlo_bot import report_scheduler
        from svitlo_bot.notifications import deliver_one

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 100005
        location_id = None
        start = datetime(2026, 1, 1, 7, 59, tzinfo=timezone.utc)
        end = datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc)
        try:
            await db.remember_user(pool, owner, 'owner')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Звіт')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await pool.execute('UPDATE users SET approved_at=$2 WHERE id=$1', owner, start - timedelta(days=1))
            await pool.execute('UPDATE recipients SET daily_since=$2, monthly_since=$2, yearly_since=$2 WHERE location_id=$1', location_id, start - timedelta(days=1))
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", start)
            self.assertEqual(await report_scheduler.schedule(pool, end), 3)
            self.assertEqual(await report_scheduler.schedule(pool, end), 0)
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", start)
            self.assertEqual(await report_scheduler.schedule(pool, end), 0)
            bot = AsyncMock()
            bot.send_photo.side_effect = [OSError('temporary'), None, None, None]
            self.assertTrue(await deliver_one(pool, bot))
            first = await pool.fetchrow('SELECT image, text FROM notification_queue WHERE location_id=$1 AND attempts=1', location_id)
            self.assertTrue(bytes(first['image']).startswith(b'\x89PNG'))
            self.assertIn('Сформовано:', first['text'])
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE location_id=$1', location_id)
            for _ in range(3):
                self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_photo.await_count, 4)
            self.assertIn('Немає даних', bot.send_photo.await_args.kwargs['caption'])
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND delivered AND image IS NOT NULL', location_id), 3)
            self.assertEqual(await pool.fetchval('SELECT image FROM notification_queue WHERE location_id=$1 AND attempts=1', location_id), first['image'])
            self.assertEqual(await pool.fetchval('SELECT text FROM notification_queue WHERE location_id=$1 AND attempts=1', location_id), first['text'])
            await db.toggle_report(pool, location_id, owner, 'month')
            feb_start = datetime(2026, 2, 1, 7, 59, tzinfo=timezone.utc)
            feb_end = datetime(2026, 2, 1, 9, 1, tzinfo=timezone.utc)
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", feb_start)
            self.assertEqual(await report_scheduler.schedule(pool, feb_end), 1)
            await db.toggle_report(pool, location_id, owner, 'month')
            await pool.execute("UPDATE scheduler_state SET last_check=$1 WHERE name='reports'", feb_start)
            self.assertEqual(await report_scheduler.schedule(pool, feb_end), 0)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.execute("UPDATE scheduler_state SET last_check=now() WHERE name='reports'")
            await pool.close()

    async def test_emergency_messages_are_separate_and_configurable(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.schedule_alerts import update_day
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.statistics import KYIV
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100032, None
        try:
            await db.remember_user(pool, owner, 'emergency_test')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date()
            slots = {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}
            normal = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': slots}
            await update_day(pool, location, day, normal, 'UNKNOWN', now, now)
            await pool.execute('UPDATE recipients SET schedule_updates=false WHERE location_id=$1', location_id)
            await update_day(pool, location, day, {**normal, 'emergency': True}, 'UNKNOWN', now, now)
            await update_day(pool, location, day, {**normal, 'emergency': True}, 'UNKNOWN', now, now)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('Запроваджено екстрені відключення', bot.send_message.await_args.args[1])
            self.assertNotIn('ОНОВЛЕННЯ ГРАФІКА', bot.send_message.await_args.args[1])
            self.assertFalse(await deliver_one(pool, bot))
            await update_day(pool, location, day, {**normal, 'emergency_known': False}, 'UNKNOWN', now, now)
            self.assertTrue(await pool.fetchval('SELECT emergency_state FROM locations WHERE id=$1', location_id))
            self.assertFalse(await deliver_one(pool, bot))
            missing = {**normal, 'emergency': True, 'available': False, 'slots': {key: 'UNKNOWN' for key in slots}}
            await update_day(pool, location, day, missing, 'UNKNOWN', now, now)
            await update_day(pool, location, day, normal, 'UNKNOWN', now, now)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('екстрені відключення скасовано', bot.send_message.await_args.args[1])
            self.assertFalse(await deliver_one(pool, bot))
            await pool.execute('UPDATE recipients SET schedule_updates=true WHERE location_id=$1', location_id)
            self.assertFalse(await db.toggle_emergency_notifications(pool, owner, location_id))
            await update_day(pool, location, day, {**normal, 'emergency': True}, 'UNKNOWN', now, now)
            self.assertFalse(await deliver_one(pool, bot))
            changed = {**normal, 'emergency': True, 'slots': {key: 'OFF' for key in slots}}
            await update_day(pool, location, day, changed, 'UNKNOWN', now, now)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('ОНОВЛЕННЯ ГРАФІКА', bot.send_message.await_args.args[1])
            self.assertFalse(await deliver_one(pool, bot))
            self.assertIsNone(await db.toggle_emergency_notifications(pool, owner + 1, location_id))
            self.assertTrue(await db.toggle_emergency_notifications(pool, owner, location_id))
            await update_day(pool, location, day, {**changed, 'emergency': False}, 'UNKNOWN', now, now)
            self.assertTrue(await deliver_one(pool, bot))
            changed_again = {**normal, 'emergency': True, 'slots': slots}
            await update_day(pool, location, day, changed_again, 'UNKNOWN', now, now)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('ОНОВЛЕННЯ ГРАФІКА', bot.send_message.await_args.args[1])
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('Запроваджено екстрені відключення', bot.send_message.await_args.args[1])
            self.assertFalse(await deliver_one(pool, bot))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_emergency_state_survives_midnight_and_queued_alerts_are_cancelled(self):
        from datetime import datetime, timedelta, timezone
        from svitlo_bot.schedule_alerts import update_day
        from svitlo_bot.statistics import KYIV
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100033, None
        try:
            await db.remember_user(pool, owner, 'emergency_midnight')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date()
            result = {'date': day.isoformat(), 'available': True, 'emergency': True,
                      'slots': {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}}
            await update_day(pool, location, day, result, 'UNKNOWN', now, now)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND emergency_alert', location_id), 1)
            tomorrow = day + timedelta(days=1)
            next_time = now + timedelta(days=1)
            await update_day(pool, location, tomorrow, {**result, 'date': tomorrow.isoformat()}, 'UNKNOWN', next_time, next_time)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND emergency_alert', location_id), 1)
            self.assertFalse(await db.toggle_emergency_notifications(pool, owner, location_id))
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE location_id=$1 AND emergency_alert', location_id))
            self.assertTrue(await db.toggle_emergency_notifications(pool, owner, location_id))
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE location_id=$1 AND emergency_alert', location_id))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_schedule_changes_cancel_outdated_warnings(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.schedule_alerts import update_day
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.statistics import KYIV

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 174100936
        location_id = None
        try:
            await db.add_location(pool, owner, 'Графік')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date() + timedelta(days=1)
            slots = {f'{h:02d}:{m:02d}': ('OFF' if 12 <= h < 18 else 'ON') for h in range(24) for m in (0, 30)}
            result = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': slots}
            await update_day(pool, location, day, result, 'ON', now, now)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1', location_id), 3)
            await update_day(pool, location, day, result, 'ON', now, now)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1', location_id), 3)
            slots2 = {key: ('OFF' if 13 <= int(key[:2]) < 18 else 'ON') for key in slots}
            await update_day(pool, location, day, {**result, 'slots': slots2}, 'ON', now, now)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND abandoned', location_id), 3)
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1 AND NOT abandoned', location_id), 3)
            await pool.execute("UPDATE notification_queue SET abandoned=true WHERE location_id=$1 AND schedule_deadline IS NULL", location_id)
            warning_id = await pool.fetchval('SELECT id FROM notification_queue WHERE location_id=$1 AND NOT abandoned AND schedule_deadline IS NOT NULL ORDER BY id LIMIT 1', location_id)
            await pool.execute("UPDATE notification_queue SET next_attempt=now(), schedule_deadline=now()+interval '7 minutes' WHERE id=$1", warning_id)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('🔌 Через 7 хвилин відключення електроенергії за графіком.', bot.send_message.await_args.args[1])
            await db.set_schedule(pool, owner, location_id, 1, 'other', '1.1')
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE location_id=$1 AND NOT delivered AND NOT abandoned', location_id)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 1)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner)
            await pool.close()

    async def test_combined_schedule_update_is_sent_once_and_replaced(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.schedule_alerts import update_days
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.statistics import KYIV

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 174100936, None
        try:
            await db.add_location(pool, owner, 'Дім')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            today = now.astimezone(KYIV).date()
            tomorrow = today + timedelta(days=1)
            all_on = {f'{h:02d}:{m:02d}': 'ON' for h in range(24) for m in (0, 30)}
            def result(day, slots):
                return {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': slots}
            await update_days(pool, location, [(today, result(today, all_on), 'ON'), (tomorrow, result(tomorrow, all_on), 'ON')], now, now)
            await pool.execute('UPDATE notification_queue SET abandoned=true WHERE location_id=$1', location_id)
            changed = {key: 'OFF' for key in all_on}
            await update_days(pool, location, [(today, result(today, changed), 'ON'), (tomorrow, result(tomorrow, changed), 'OFF')], now, now)
            queued = await pool.fetch("SELECT id,text FROM notification_queue WHERE location_id=$1 AND schedule_day IS NOT NULL AND schedule_deadline IS NULL AND NOT abandoned", location_id)
            self.assertEqual(len(queued), 1)
            self.assertIn('СЬОГОДНІ', queued[0]['text'])
            self.assertIn('ЗАВТРА', queued[0]['text'])
            self.assertIn('Без світла 24 год', queued[0]['text'])
            previous_id = queued[0]['id']
            await update_days(pool, location, [(today, result(today, changed), 'OFF'), (tomorrow, result(tomorrow, changed), 'OFF')], now, now)
            row = await pool.fetchrow('SELECT abandoned,schedule_revision FROM notification_queue WHERE id=$1', previous_id)
            self.assertFalse(row['abandoned'])
            self.assertEqual(row['schedule_revision'], await pool.fetchval('SELECT revision FROM schedule_versions WHERE location_id=$1 AND day=$2', location_id, today))
            await update_days(pool, location, [(today, result(today, changed), 'OFF'), (tomorrow, result(tomorrow, all_on), 'OFF')], now, now)
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE id=$1', previous_id))
            queued = await pool.fetch("SELECT id,text FROM notification_queue WHERE location_id=$1 AND schedule_day IS NOT NULL AND schedule_deadline IS NULL AND NOT abandoned", location_id)
            self.assertEqual(len(queued), 1)
            self.assertIn('Зі світлом 24 год', queued[0]['text'])
            await pool.execute("UPDATE notification_queue SET next_attempt=now()+interval '1 day' WHERE location_id=$1 AND schedule_deadline IS NOT NULL", location_id)
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            self.assertIn('ОНОВЛЕННЯ ГРАФІКА', bot.send_message.await_args.args[1])
            self.assertIn('ЗАВТРА', bot.send_message.await_args.args[1])
            await pool.execute("""INSERT INTO notification_queue(location_id,event_key,chat_id,text,schedule_day,schedule_revision)
                SELECT $1,'legacy_schedule',chat_id,$2,$3,$4 FROM recipients WHERE location_id=$1""",
                location_id, 'СЬОГОДНІ\n\n📅 ЗАВТРА (03.12.2026)\n⚠️ Аварійні відключення\n⚪ Графік не опубліковано.',
                today, await pool.fetchval('SELECT revision FROM schedule_versions WHERE location_id=$1 AND day=$2', location_id, today))
            self.assertTrue(await deliver_one(pool, bot))
            self.assertNotIn('ЗАВТРА', bot.send_message.await_args.args[1])
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.close()

    async def test_schedule_warning_preference_and_stale_data(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.schedule_alerts import update_day
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.statistics import KYIV
        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner = 174100936
        location_id = None
        try:
            await db.add_location(pool, owner, 'Тест оповіщення')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date() + timedelta(days=1)
            slots = {f'{h:02d}:{m:02d}': ('OFF' if h >= 12 else 'ON') for h in range(24) for m in (0, 30)}
            schedule = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': slots}
            last_check = now - timedelta(minutes=25)
            await update_day(pool, location, day, schedule, 'ON', now, now, last_check)
            self.assertEqual(await pool.fetchval('SELECT checked_at FROM schedule_versions WHERE location_id=$1 AND day=$2', location_id, day), last_check)
            await db.change_schedule_preference(pool, location_id, owner, '60')
            await update_day(pool, location, day, schedule, 'ON', now, now)
            current = await pool.fetchrow('SELECT id,next_attempt,schedule_deadline FROM notification_queue WHERE location_id=$1 AND schedule_recipient_generation=2', location_id)
            self.assertEqual(current['schedule_deadline'] - current['next_attempt'], timedelta(minutes=60))
            await pool.execute('UPDATE notification_queue SET abandoned=true WHERE location_id=$1 AND id<>$2', location_id, current['id'])
            await pool.execute("UPDATE schedule_versions SET checked_at=now()-interval '36 minutes' WHERE location_id=$1", location_id)
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE id=$1', current['id'])
            bot = AsyncMock()
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_not_awaited()
            self.assertFalse(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE id=$1', current['id']))
            await db.change_schedule_preference(pool, location_id, owner, 'warnings')
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE id=$1', current['id'])
            self.assertTrue(await deliver_one(pool, bot))
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE id=$1', current['id']))
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1 AND owner_id=$2', location_id, owner)
            await pool.close()

    async def test_statistics_use_local_observations_without_zabbix_archive(self):
        from datetime import datetime, timedelta, timezone
        from svitlo_bot.monitoring import power_intervals
        from svitlo_bot.statistics import calculate

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100010, None
        try:
            await db.remember_user(pool, owner, 'owner')
            await db.set_approval(pool, owner, True)
            await db.add_location(pool, owner, 'Дім')
            location_id = (await db.list_locations(pool, owner))[-1]['id']
            start = datetime.fromtimestamp(int(datetime.now(timezone.utc).timestamp()) - 300, timezone.utc)
            await db.record_observation(pool, owner, location_id, 'live', 'zabbix', '2', 'ON', start, start + timedelta(seconds=20))
            await db.record_observation(pool, owner, location_id, 'lost', 'zabbix', '', 'UNKNOWN', start + timedelta(seconds=20), start + timedelta(seconds=180))
            queued = await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1', location_id)
            clock = int(start.timestamp())
            await pool.execute("INSERT INTO zabbix_item_cursors(location_id,stream_key,host_id,item_id,next_clock) VALUES($1,'stream','1','2',$2)", location_id, clock)
            await pool.executemany("INSERT INTO zabbix_item_history(location_id,stream_key,clock,ns,value) VALUES($1,'stream',$2,0,$3)",
                [(location_id, clock + second, value) for second, value in ((10, '2'), (40, '2'), (70, '1'), (100, '1'))])
            intervals = await power_intervals(pool, owner, location_id, start, start + timedelta(seconds=180))
            result = calculate(intervals, start, start + timedelta(seconds=180))
            self.assertEqual((result.on, result.off, result.unknown), (timedelta(seconds=20), timedelta(), timedelta(seconds=160)))
            self.assertEqual(await pool.fetchval('SELECT count(*) FROM notification_queue WHERE location_id=$1', location_id), queued)
            self.assertFalse(await db.latest_zabbix_item_history(pool, owner + 1, location_id))
            self.assertEqual(len(await db.latest_zabbix_item_history(pool, owner, location_id)), 4)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_schedule_warnings_cancelled_symmetrically_by_fresh_observations(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from svitlo_bot.notifications import deliver_one
        from svitlo_bot.schedule_alerts import update_day
        from svitlo_bot.statistics import KYIV

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id = 100034, None
        try:
            await db.remember_user(pool, owner, 'warning_filter')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Дім')
            await db.add_self_recipient(pool, owner, location_id)
            await db.set_schedule(pool, owner, location_id, 1, 'kyiv', '1.1')
            location = await pool.fetchrow('SELECT id,name,schedule_source,region,queue FROM locations WHERE id=$1', location_id)
            now = datetime.now(timezone.utc)
            day = now.astimezone(KYIV).date() + timedelta(days=1)
            slots = {f'{h:02d}:{m:02d}': ('OFF' if 10 <= h < 14 else 'ON') for h in range(24) for m in (0, 30)}
            schedule = {'date': day.isoformat(), 'available': True, 'emergency': False, 'slots': slots}
            await update_day(pool, location, day, schedule, 'ON', now, now)
            rows = await pool.fetch("""SELECT id,event_key FROM notification_queue
                WHERE location_id=$1 AND schedule_deadline IS NOT NULL ORDER BY schedule_deadline""", location_id)
            self.assertEqual(len(rows), 2)
            off_id = next(r['id'] for r in rows if ':OFF:' in r['event_key'])
            on_id = next(r['id'] for r in rows if ':ON:' in r['event_key'])
            await pool.execute('UPDATE notification_queue SET abandoned=true WHERE location_id=$1 AND schedule_deadline IS NULL', location_id)
            bot = AsyncMock()
            # Fresh ON observation: restoration warning (ON) is abandoned, outage warning (OFF) is sent.
            await db.record_observation(pool, owner, location_id, 'ping-on', 'ping', '8.8.8.8:up', 'ON', now, now + timedelta(minutes=2))
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE id=$1', on_id)
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_not_awaited()
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE id=$1', on_id))
            await pool.execute('UPDATE notification_queue SET next_attempt=now() WHERE id=$1', off_id)
            self.assertTrue(await deliver_one(pool, bot))
            bot.send_message.assert_awaited_once()
            self.assertIn('відключення', bot.send_message.await_args.args[1])
            # Re-queue OFF warning with fresh OFF observation -> abandoned.
            await pool.execute('UPDATE notification_queue SET delivered=false, abandoned=false, next_attempt=now() WHERE id=$1', off_id)
            await db.record_observation(pool, owner, location_id, 'ping-off', 'ping', '8.8.8.8:down', 'OFF', now + timedelta(seconds=1), now + timedelta(minutes=2))
            await pool.execute("UPDATE notification_queue SET abandoned=true WHERE location_id=$1 AND event_key='ping-off'", location_id)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 1)
            self.assertTrue(await pool.fetchval('SELECT abandoned FROM notification_queue WHERE id=$1', off_id))
            # Expired observation -> warning is delivered.
            await pool.execute('UPDATE notification_queue SET delivered=false, abandoned=false, next_attempt=now() WHERE id=$1', off_id)
            await db.record_observation(pool, owner, location_id, 'ping-stale', 'ping', '8.8.8.8:down', 'OFF', now - timedelta(minutes=5), now - timedelta(minutes=1))
            await pool.execute("UPDATE observations SET valid_until=now()-interval '1 second' WHERE location_id=$1", location_id)
            self.assertTrue(await deliver_one(pool, bot))
            self.assertEqual(bot.send_message.await_count, 2)
        finally:
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()

    async def test_ping_source_runs_without_encryption_key(self):
        import asyncio
        from unittest.mock import patch
        from svitlo_bot import source_manager

        pool = await db.connect(os.environ['TEST_DATABASE_URL'])
        owner, location_id, manager = 100035, None, None
        started = []

        async def fake_ping_worker(_pool, owner_id, loc_id, host, allowed_private):
            started.append((owner_id, loc_id, host, tuple(allowed_private)))
            await asyncio.Event().wait()

        try:
            await db.remember_user(pool, owner, 'ping_owner')
            await db.set_approval(pool, owner, True)
            location_id = await db.add_location(pool, owner, 'Роутер')
            self.assertTrue(await db.set_monitoring_source(pool, owner, location_id, 'ping', {'host': 'router.example'}, b''))
            self.assertFalse(await db.encrypted_monitoring_sources_exist(pool))
            with patch('svitlo_bot.source_manager.ping_worker.run', fake_ping_worker):
                manager = asyncio.create_task(source_manager.run(pool, None, None, [], interval=.01, ping_allowed=('router.example',)))
                for _ in range(200):
                    if started:
                        break
                    await asyncio.sleep(.01)
            self.assertEqual(started, [(owner, location_id, 'router.example', ('router.example',))])
        finally:
            if manager is not None:
                manager.cancel()
                await asyncio.gather(manager, return_exceptions=True)
            if location_id is not None:
                await pool.execute('DELETE FROM locations WHERE id=$1', location_id)
            await pool.execute('DELETE FROM users WHERE id=$1', owner)
            await pool.close()
