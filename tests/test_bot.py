import unittest
from unittest.mock import AsyncMock

from svitlo_bot.__main__ import AccessControl, CallbackAccess, add, add_recipient, admin_buttons, locations, set_schedule, show_schedule, show_status, format_day, user_buttons
from svitlo_bot.schedules import schedule_for
from datetime import date
from svitlo_bot import db


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_add_rejects_empty_name(self):
        message = AsyncMock()
        message.text = "/add   "
        pool = AsyncMock()
        await add(message, pool)
        pool.execute.assert_not_awaited()
        message.answer.assert_awaited_once()

    async def test_unapproved_user_cannot_run_commands(self):
        from unittest.mock import patch
        message = AsyncMock()
        message.from_user.id = 777
        message.chat.type = 'private'
        handler = AsyncMock()
        with patch('svitlo_bot.__main__.db.approved', AsyncMock(return_value=False)), patch('svitlo_bot.__main__.db.request_access', AsyncMock()) as request:
            await AccessControl()(handler, message, {'pool': object()})
        handler.assert_not_awaited()
        request.assert_awaited_once()

    async def test_channel_requires_bot_post_permission(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        message = AsyncMock()
        message.from_user.id = 174100936
        message.text = "/recipient 1 -100123456"
        bot = AsyncMock()
        bot.get_chat.return_value = SimpleNamespace(type='channel')
        bot.get_me.return_value = SimpleNamespace(id=5)
        bot.get_chat_member.side_effect = [SimpleNamespace(status='administrator', can_post_messages=False), SimpleNamespace(status='administrator')]
        with patch('svitlo_bot.__main__.db.recipient_location', AsyncMock(return_value={'id': 1})), patch('svitlo_bot.__main__.db.add_recipient', AsyncMock()) as save:
            await add_recipient(message, object(), bot)
        save.assert_not_awaited()
        self.assertIn('право публікації', message.answer.await_args.args[0])

    async def test_unapproved_callback_is_blocked(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.message.chat.type = 'private'
        handler = AsyncMock()
        with patch('svitlo_bot.__main__.db.approved', AsyncMock(return_value=False)):
            await CallbackAccess()(handler, callback, {'pool': object()})
        handler.assert_not_awaited()
        callback.answer.assert_awaited_once()

    async def test_foreign_object_button_cannot_be_configured(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:loc:42'
        callback.from_user.id = 777
        state = AsyncMock()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await user_buttons(callback, state, object(), object())
        state.update_data.assert_not_awaited()
        self.assertIn('не знайдено', callback.message.answer.await_args.args[0])

    async def test_rename_checks_ownership_before_prompt_and_save(self):
        from unittest.mock import patch
        from svitlo_bot.__main__ import receive_location_rename
        callback = AsyncMock()
        callback.data = 'ui:renameloc:42'
        callback.from_user.id = 777
        state = AsyncMock()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await user_buttons(callback, state, object(), object())
        state.set_state.assert_not_awaited()
        message = AsyncMock()
        message.text = 'Нова назва'
        message.from_user.id = 777
        state.get_data.return_value = {'rename_location_id': 42}
        with patch('svitlo_bot.__main__.db.rename_location', AsyncMock(return_value=False)) as rename:
            await receive_location_rename(message, state, object())
        self.assertEqual(rename.await_args.args[1:], (777, 42, 'Нова назва'))
        self.assertIn('не знайдено', message.answer.await_args.args[0])

    async def test_foreign_statistics_are_not_read(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:stats:42:day:0'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)), patch('svitlo_bot.__main__.db.observation_history', AsyncMock()) as history:
            await user_buttons(callback, AsyncMock(), object(), object())
        history.assert_not_awaited()

    async def test_notification_button_controls_only_own_recipient(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.data = 'ui:notactual:42'
        row = {'chat_id': 777, 'daily_since': True, 'monthly_since': True, 'yearly_since': True,
               'schedule_updates': True, 'schedule_warnings': True, 'actual_enabled': True, 'warning_minutes': 30}
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[row])), \
             patch('svitlo_bot.__main__.db.toggle_actual', AsyncMock()) as toggle:
            await user_buttons(callback, AsyncMock(), object(), object())
        self.assertEqual(toggle.await_args.args[1:], (42, 777))
        self.assertIn('сповіщення', callback.message.answer.await_args.args[0])

    async def test_foreign_notification_settings_are_not_changed(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.data = 'ui:notactual:42'
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)), \
             patch('svitlo_bot.__main__.db.toggle_actual', AsyncMock()) as toggle:
            await user_buttons(callback, AsyncMock(), object(), object())
        toggle.assert_not_awaited()

    async def test_foreign_custom_statistics_cannot_be_configured(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:statinput:42:day'
        callback.from_user.id = 777
        state = AsyncMock()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await user_buttons(callback, state, object(), object())
        state.set_state.assert_not_awaited()

    async def test_non_admin_cannot_view_diagnostics(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'adm:diagnostics'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.diagnostics.snapshot', AsyncMock()) as snapshot:
            await admin_buttons(callback, AsyncMock(), object())
        snapshot.assert_not_awaited()

    async def test_foreign_zabbix_archive_is_not_read(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:zbxlog:42'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)), patch('svitlo_bot.__main__.db.latest_zabbix_events', AsyncMock()) as history:
            await user_buttons(callback, AsyncMock(), object(), object())
        history.assert_not_awaited()

    async def test_non_admin_cannot_approve_with_button(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'adm:approve:123'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.set_approval', AsyncMock()) as approve:
            await admin_buttons(callback, AsyncMock(), object())
        approve.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs['show_alert'])

    async def test_schedule_buttons_validate_and_save_selection(self):
        from unittest.mock import patch

        class State:
            def __init__(self):
                self.data = {}
            async def update_data(self, **values):
                self.data.update(values)
            async def get_data(self):
                return self.data.copy()
            async def clear(self):
                self.data.clear()

        state = State()
        callback = AsyncMock()
        callback.from_user.id = 777
        schedules = AsyncMock()
        schedules.get.return_value = ({'regions': [{'cpu': 'kyiv', 'name_ua': 'Київ', 'schedule': {'1.1': {}}}]}, None, False)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), patch('svitlo_bot.__main__.db.set_schedule', AsyncMock(return_value=True)) as save:
            for data in ('ui:loc:42', 'ui:src:1', 'ui:region:0', 'ui:queue:0'):
                callback.data = data
                await user_buttons(callback, state, object(), schedules)
        self.assertEqual(save.await_args.args[1:], (777, 42, 1, 'kyiv', '1.1'))
        self.assertEqual(state.data, {})

    async def test_locations_use_sender_id(self):
        message = AsyncMock()
        message.from_user.id = 42
        pool = AsyncMock()
        pool.fetch.return_value = [{"id": 1, "name": "Дім"}]
        await locations(message, pool)
        self.assertEqual(pool.fetch.await_args.args[1], 42)
        self.assertIn("Дім", message.answer.await_args.args[0])

    async def test_add_uses_parameters(self):
        pool = AsyncMock()
        await db.add_location(pool, 42, "Дім")
        self.assertEqual(pool.execute.await_args.args[1:], (42, "Дім"))

    async def test_schedule_checks_owner(self):
        message = AsyncMock()
        message.text = "/schedule 123"
        message.from_user.id = 42
        pool = AsyncMock()
        pool.fetchrow.return_value = None
        schedules = AsyncMock()
        await show_schedule(message, pool, schedules)
        self.assertEqual(pool.fetchrow.await_args.args[1:], (123, 42))
        schedules.get.assert_not_awaited()

    async def test_schedule_uses_saved_version_during_api_failure(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        import aiohttp
        message = AsyncMock()
        message.text = '/schedule 123'
        message.from_user.id = 42
        location = {'name': 'Дім', 'schedule_source': 1, 'region': 'x', 'queue': '1'}
        result = {'available': False, 'emergency': False, 'slots': {}}
        saved = {'content': {'schedule': result}, 'fetched_at': datetime.now(timezone.utc)}
        schedules = AsyncMock()
        schedules.get.side_effect = aiohttp.ClientConnectionError()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)), patch('svitlo_bot.__main__.db.saved_schedule', AsyncMock(side_effect=[saved, None])) as stored:
            await show_schedule(message, object(), schedules)
        self.assertEqual(stored.await_count, 2)
        self.assertIn('застарілими', message.answer.await_args_list[0].args[0])
        self.assertIn('Графік не опубліковано', message.answer.await_args_list[1].args[0])

    async def test_setting_invalid_queue_does_not_update(self):
        message = AsyncMock()
        message.text = "/set_schedule 1 1 test invalid"
        schedules = AsyncMock()
        schedules.get.return_value = ({"regions": [{"cpu": "test", "schedule": {"1.1": {}}}]}, None, False)
        pool = AsyncMock()
        await set_schedule(message, pool, schedules)
        pool.execute.assert_not_awaited()

    async def test_status_hides_unknown_and_expired(self):
        from datetime import datetime, timedelta, timezone
        message = AsyncMock()
        message.text = "/status 1"
        message.from_user.id = 42
        pool = AsyncMock()
        pool.fetchrow.side_effect = [{"name": "Дім"}, {"state": "ON", "valid_until": datetime.now(timezone.utc) - timedelta(seconds=1)}]
        await show_status(message, pool)
        self.assertIn("невідомий", message.answer.await_args.args[0])

    def test_format_schedule_groups_slots_and_marks_missing(self):
        source = {"regions": [{"cpu": "test", "schedule": {"1.1": {"2026-11-07": {"00:00": 1, "00:30": 1, "01:00": 2}}}}]}
        rendered = format_day(schedule_for(source, "test", "1.1", date(2026, 11, 7)))
        self.assertIn("00:00–01:00: 🟢", rendered)
        self.assertIn("01:30–24:00: ⚪", rendered)


if __name__ == "__main__":
    unittest.main()
