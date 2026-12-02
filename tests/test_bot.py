import unittest
from unittest.mock import AsyncMock

from svitlo_bot.__main__ import AccessControl, CallbackAccess, add, add_recipient, admin_buttons, locations, set_schedule, show_schedule, show_status, user_buttons
from svitlo_bot import db


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_dtek_address_is_deleted_encrypted_and_not_echoed(self):
        from unittest.mock import patch
        from cryptography.fernet import Fernet
        from svitlo_bot.__main__ import receive_dtek_address
        message, state = AsyncMock(), AsyncMock()
        message.text = 'Місто | Таємна вулиця | 77'
        message.from_user.id = 42
        state.get_data.return_value = {'dtek_location': 3}
        cipher = Fernet(Fernet.generate_key())
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'id': 3})), \
                patch('svitlo_bot.__main__.db.set_address_source', AsyncMock(return_value=True)) as save:
            await receive_dtek_address(message, state, object(), cipher)
        message.delete.assert_awaited_once()
        encrypted = save.await_args.args[3]
        self.assertNotIn('Таємна'.encode(), encrypted)
        self.assertIn('Таємна'.encode(), cipher.decrypt(encrypted))
        self.assertNotIn('Таємна', message.answer.await_args.args[0])

    async def test_main_menu_has_shortcuts_and_notifications_open_recipients(self):
        from unittest.mock import patch
        from svitlo_bot.__main__ import menu, choose_location_message
        labels = {button.text for row in menu.keyboard for button in row}
        self.assertTrue({'💡 Стан світла', '📅 Графік відключень', '📊 Статистика', '🔔 Сповіщення', '🏠 Мої об’єкти'} <= labels)
        message = AsyncMock()
        message.text = '🔔 Сповіщення'
        message.from_user.id = 777
        with patch('svitlo_bot.__main__.db.list_locations', AsyncMock(return_value=[{'id': 42, 'name': 'Дім'}])):
            await choose_location_message(message, object())
        keyboard = message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual(keyboard[0][0].callback_data, 'ui:objectrec:42')

    async def test_add_rejects_empty_name(self):
        message = AsyncMock()
        message.text = "/add   "
        pool = AsyncMock()
        await add(message, pool)
        pool.fetchval.assert_not_awaited()
        message.answer.assert_awaited_once()

    async def test_unapproved_user_cannot_run_commands(self):
        from unittest.mock import patch
        message = AsyncMock()
        message.from_user.id = 777
        message.chat.type = 'private'
        handler = AsyncMock()
        with patch('svitlo_bot.__main__.db.remember_user', AsyncMock(return_value=False)) as request:
            await AccessControl()(handler, message, {'pool': object()})
        handler.assert_not_awaited()
        request.assert_awaited_once()

    async def test_admin_adds_by_id_and_verified_username(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from svitlo_bot.__main__ import receive_add_user
        message, state = AsyncMock(), AsyncMock()
        message.from_user.id = 174100936
        with patch('svitlo_bot.__main__.db.add_user', AsyncMock()) as add_user, \
             patch('svitlo_bot.__main__.db.users_by_username', AsyncMock(return_value=[{'id': 55}, {'id': 77}])):
            message.text = '12345'
            await receive_add_user(message, state, object())
            self.assertEqual(add_user.await_args.args[1:], (12345, None))
            message.bot.get_chat.side_effect = [SimpleNamespace(type='private', username='old_name'), SimpleNamespace(type='private', username='Example')]
            message.text = '@example'
            await receive_add_user(message, state, object())
            self.assertEqual(add_user.await_args.args[1:], (77, 'example'))
            self.assertEqual(add_user.await_count, 2)

    async def test_unknown_username_and_non_admin_never_grant_access(self):
        from unittest.mock import patch
        from svitlo_bot.__main__ import receive_add_user
        message, state = AsyncMock(), AsyncMock()
        message.from_user.id, message.text = 174100936, '@unknown'
        with patch('svitlo_bot.__main__.db.add_user', AsyncMock()) as add_user, \
             patch('svitlo_bot.__main__.db.users_by_username', AsyncMock(return_value=[])):
            await receive_add_user(message, state, object())
            self.assertIn('не знайдено', message.answer.await_args.args[0])
            message.from_user.id, message.text = 999, '12345'
            await receive_add_user(message, state, object())
            add_user.assert_not_awaited()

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
        row = {'chat_id': 777, 'daily_since': True, 'weekly_since': True, 'monthly_since': True, 'yearly_since': True,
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

    async def test_only_admin_can_send_test_notifications(self):
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.data = 'adm:test:power_off'
        await admin_buttons(callback, AsyncMock(), AsyncMock())
        callback.message.answer.assert_not_awaited()
        callback.message.answer_photo.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs['show_alert'])

    async def test_each_test_notification_is_marked_and_uses_no_database(self):
        callback = AsyncMock()
        callback.from_user.id = 174100936
        callback.data = 'adm:tests'
        pool = AsyncMock()
        await admin_buttons(callback, AsyncMock(), pool)
        keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        actions = [row[0].callback_data for row in keyboard if row[0].callback_data.startswith('adm:test:')]
        self.assertEqual(len(actions), 14)
        self.assertIn('adm:test:report_week', actions)
        for action in actions:
            callback.data = action
            callback.message.answer.reset_mock()
            callback.message.answer_photo.reset_mock()
            await admin_buttons(callback, AsyncMock(), pool)
            if action.startswith('adm:test:report_'):
                callback.message.answer_photo.assert_awaited_once()
                self.assertIn('ТЕСТОВЕ ПОВІДОМЛЕННЯ', callback.message.answer_photo.await_args.kwargs['caption'])
            else:
                callback.message.answer.assert_awaited_once()
                self.assertIn('ТЕСТОВЕ ПОВІДОМЛЕННЯ', callback.message.answer.await_args.args[0])
        pool.assert_not_awaited()
        pool.fetch.assert_not_awaited()
        pool.execute.assert_not_awaited()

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

    async def test_alerts_buttons_save_selected_area_and_operator(self):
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
        overview = {'regions': [{'cpu': 'kyiv', 'name_ua': 'Київ'}, {'cpu': 'lviv', 'name_ua': 'Львів'}]}
        operators = {'regions': [{'cpu': 'lviv:operator', 'name_ua': 'operator', 'schedule': {'1.1': {}}}]}
        schedules.get.side_effect = [(overview, None, False)] + [(operators, None, False)] * 3
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), patch('svitlo_bot.__main__.db.set_schedule', AsyncMock(return_value=True)) as save:
            for data in ('ui:loc:42', 'ui:src:3', 'ui:area:1', 'ui:region:0', 'ui:queue:0'):
                callback.data = data
                await user_buttons(callback, state, object(), schedules)
        self.assertEqual(save.await_args.args[1:], (777, 42, 3, 'lviv:operator', '1.1'))
        self.assertTrue(schedules.get.await_args_list[1].args[0].endswith('/lviv/shutdowns'))

    async def test_schedule_queue_selection_uses_only_selected_api_and_numeric_order(self):
        callback, state, schedules = AsyncMock(), AsyncMock(), AsyncMock()
        callback.data, callback.from_user.id = 'ui:region:0', 777
        state.get_data.return_value = {'source': 1, 'regions': ['dnipro-dnem'], 'location_id': 42}
        queues = {'10.1': {}, '2.1': {}, '18.1': {}, '1.1': {}}
        schedules.get.return_value = ({'regions': [{'cpu': 'dnipro-dnem', 'schedule': queues}]}, None, False)
        await user_buttons(callback, state, object(), schedules)
        keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual([row[0].text for row in keyboard[:-1]], ['1.1', '2.1', '10.1', '18.1'])
        self.assertEqual(state.update_data.await_args.kwargs['queues'], ['1.1', '2.1', '10.1', '18.1'])

    async def test_weekly_report_can_be_toggled_for_owner_and_channel(self):
        from unittest.mock import patch
        recipient = {'chat_id': 777, 'daily_since': True, 'weekly_since': True, 'monthly_since': True,
                     'yearly_since': True, 'schedule_updates': True, 'schedule_warnings': True,
                     'warning_minutes': 30, 'actual_enabled': True}
        callback = AsyncMock()
        callback.from_user.id, callback.data = 777, 'ui:notreport:42:week'
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
                patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[recipient])), \
                patch('svitlo_bot.__main__.db.toggle_report', AsyncMock()) as toggle:
            await user_buttons(callback, AsyncMock(), object(), object())
            toggle.assert_awaited_once()
            self.assertEqual(toggle.await_args.args[1:], (42, 777, 'week'))
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('ui:notreport:42:week', actions)
        callback.from_user.id, callback.data = 174100936, 'adm:toggle:42:777:week'
        with patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[recipient])), \
                patch('svitlo_bot.__main__.db.toggle_report', AsyncMock()) as toggle, \
                patch('svitlo_bot.__main__.recipient_name', AsyncMock(return_value='Отримувач')):
            await admin_buttons(callback, AsyncMock(), object())
            self.assertEqual(toggle.await_args.args[1:], (42, 777, 'week'))
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('adm:toggle:42:777:week', actions)

    async def test_delete_object_requires_confirmation_and_owner(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        state = AsyncMock()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.delete_location', AsyncMock(return_value=True)) as delete, \
             patch('svitlo_bot.__main__.db.list_locations', AsyncMock(return_value=[])):
            callback.data = 'ui:delete:42'
            await user_buttons(callback, state, object(), AsyncMock())
            delete.assert_not_awaited()
            self.assertIn('вся історія', callback.message.answer.await_args.args[0])
            callback.data = 'ui:confirmdelete:42'
            await user_buttons(callback, state, object(), AsyncMock())
            self.assertEqual(delete.await_args.args[1:], (777, 42))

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
        self.assertEqual(pool.fetchval.await_args.args[1:], (42, "Дім"))

    async def test_object_menu_and_recipient_access_check_ownership(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        state = AsyncMock()
        for action in ('object', 'objectsources', 'objectrec', 'selfadd', 'selfremove'):
            callback.data = f'ui:{action}:42'
            with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)), \
                 patch('svitlo_bot.__main__.db.add_self_recipient', AsyncMock()) as add_self, \
                 patch('svitlo_bot.__main__.db.remove_recipient', AsyncMock()) as remove:
                await user_buttons(callback, state, object(), object())
            add_self.assert_not_awaited()
            remove.assert_not_awaited()
            self.assertIn('не знайдено', callback.message.answer.await_args.args[0])

    async def test_object_menu_links_to_current_object(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:object:42'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})):
            await user_buttons(callback, AsyncMock(), object(), object())
        keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        actions = [row[0].callback_data for row in keyboard]
        self.assertIn('ui:loc:42', actions)
        self.assertIn('ui:emergency:42', actions)
        self.assertNotIn('ui:dtek:42', actions)
        self.assertIn('ui:objectsources:42', actions)
        self.assertIn('ui:objectrec:42', actions)
        self.assertIn('ui:sendlist:42', actions)

    async def test_object_emergency_toggle_checks_owner(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id, callback.data = 777, 'ui:emergency:42'
        with patch('svitlo_bot.__main__.db.toggle_emergency_notifications', AsyncMock(return_value=False)) as toggle, \
                patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім', 'emergency_notifications': False})):
            await user_buttons(callback, AsyncMock(), object(), object())
            self.assertEqual(toggle.await_args.args[1:], (777, 42))
            labels = [row[0].text for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('⬜ Екстрені відключення', labels)

    async def test_dtek_address_is_in_schedule_settings(self):
        from unittest.mock import patch
        callback, pool = AsyncMock(), AsyncMock()
        callback.from_user.id = 777
        callback.data = 'ui:loc:42'
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})):
            await user_buttons(callback, AsyncMock(), pool, object())
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('ui:dtek:42', actions)
            callback.data = 'ui:dtek:42'
            pool.fetchrow.return_value = None
            await user_buttons(callback, AsyncMock(), pool, object())
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('ui:loc:42', actions)

    async def test_source_menu_has_no_old_zabbix_archive(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:objectsources:42'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.monitoring_source_status', AsyncMock(return_value=None)):
            await user_buttons(callback, AsyncMock(), object(), object())
        keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertFalse(any('архів' in row[0].text.lower() for row in keyboard))

    async def test_source_menu_offers_pause_resume_and_delete(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data, callback.from_user.id = 'ui:objectsources:42', 777
        for paused, expected in ((False, 'zb:stop:42'), (True, 'zb:resume:42')):
            with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
                 patch('svitlo_bot.__main__.db.monitoring_source_status', AsyncMock(return_value={'paused': paused})):
                await user_buttons(callback, AsyncMock(), object(), object())
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn(expected, actions)
            self.assertIn('zb:delete:42', actions)

    async def test_send_schedule_only_to_selected_object_recipient(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.data = 'ui:sendlist:42'
        callback.bot.get_chat.return_value = SimpleNamespace(title='Наш чат', full_name=None)
        recipients = [{'chat_id': -100123}]
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=recipients)), \
             patch('svitlo_bot.__main__.show_schedule', AsyncMock(return_value=True)) as show:
            await user_buttons(callback, AsyncMock(), object(), object())
            keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual(keyboard[0][0].text, '📨 Наш чат')
            callback.data = 'ui:sendto:42:-100123'
            await user_buttons(callback, AsyncMock(), object(), object())
            self.assertEqual(show.await_args.kwargs['target_chat_id'], -100123)
            callback.data = 'ui:sendto:42:-100999'
            await user_buttons(callback, AsyncMock(), object(), object())
            self.assertEqual(show.await_count, 1)
            self.assertIn('не знайдено', callback.message.answer.await_args.args[0])

    async def test_foreign_object_cannot_send_schedule(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 777
        callback.data = 'ui:sendto:42:-100123'
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)), \
             patch('svitlo_bot.__main__.show_schedule', AsyncMock()) as show:
            await user_buttons(callback, AsyncMock(), object(), object())
        show.assert_not_awaited()

    async def test_owner_can_explicitly_add_self(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:selfadd:42'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[{'chat_id': 777}])), \
             patch('svitlo_bot.__main__.db.add_self_recipient', AsyncMock()) as add_self:
            await user_buttons(callback, AsyncMock(), object(), object())
        self.assertEqual(add_self.await_args.args[1:], (777, 42))
        self.assertIn('Ви отримуєте сповіщення', callback.message.answer.await_args.args[0])

    async def test_admin_sees_recipients_directly_in_object(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        callback = AsyncMock()
        callback.data = 'ui:objectrec:42'
        callback.from_user.id = 174100936
        callback.bot.get_chat.return_value = SimpleNamespace(title='Чат будинку', full_name=None)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[{'chat_id': -100123}])):
            await user_buttons(callback, AsyncMock(), object(), object())
        keyboard = callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        actions = [row[0].callback_data for row in keyboard]
        self.assertIn('adm:add:42', actions)
        self.assertIn('adm:target:42:-100123', actions)
        self.assertIn('⚙️ Чат будинку', [row[0].text for row in keyboard])
        self.assertIn('налаштувати його сповіщення', callback.message.answer.await_args.args[0])

    async def test_admin_can_configure_group_notifications_without_personal_subscription(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 174100936
        callback.bot.get_chat.return_value = SimpleNamespace(title='Чат будинку', full_name=None)
        callback.data = 'adm:target:42:-100123'
        recipient = {'chat_id': -100123, 'daily_since': None, 'weekly_since': None, 'monthly_since': None, 'yearly_since': None,
                     'schedule_updates': True, 'schedule_warnings': True, 'actual_enabled': True, 'warning_minutes': 30}
        with patch('svitlo_bot.__main__.db.list_recipients', AsyncMock(return_value=[recipient])), \
             patch('svitlo_bot.__main__.db.toggle_actual', AsyncMock()) as toggle:
            await admin_buttons(callback, AsyncMock(), object())
            actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
            self.assertIn('adm:actual:42:-100123', actions)
            self.assertIn('adm:schedule:42:-100123:updates', actions)
            self.assertIn('adm:toggle:42:-100123:day', actions)
            self.assertIn('Чат будинку', callback.message.answer.await_args.args[0])
            callback.data = 'adm:actual:42:-100123'
            await admin_buttons(callback, AsyncMock(), object())
            self.assertEqual(toggle.await_args.args[1:], (42, -100123))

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

    async def test_schedule_warns_when_configured_queue_no_longer_exists(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo('Europe/Kyiv')).date().isoformat()
        data = {'date_today': today, 'regions': [{'cpu': 'dnipro-dnem', 'schedule': {'18.1': {today: {'00:00': 1}}}}]}
        message = AsyncMock()
        message.text, message.from_user.id = '/schedule 123', 42
        location = {'name': 'Дім', 'schedule_source': 1, 'region': 'dnipro-dnem', 'queue': '18.2'}
        schedules = AsyncMock()
        schedules.get.return_value = (data, datetime.now(timezone.utc), False)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)):
            await show_schedule(message, object(), schedules)
        self.assertIn('Налаштованої черги немає в джерелі', message.answer.await_args.args[0])
        schedules.get.return_value = (data, datetime.now(timezone.utc), True)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)):
            await show_schedule(message, object(), schedules)
        self.assertNotIn('Налаштованої черги немає в джерелі', message.answer.await_args.args[0])
        data['regions'][0]['emergency'] = True
        schedules.get.return_value = (data, datetime.now(timezone.utc), False)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)):
            await show_schedule(message, object(), schedules)
        self.assertNotIn('Налаштованої черги немає в джерелі', message.answer.await_args.args[0])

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
        message.answer.assert_awaited_once()
        text = message.answer.await_args.args[0]
        self.assertIn('застарілими', text)
        self.assertIn('Графік не опубліковано', text)
        self.assertIn('СЬОГОДНІ', text)
        self.assertNotIn('ЗАВТРА', text)

    async def test_manual_schedule_uses_same_full_template_for_both_days(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo('Europe/Kyiv')).date()
        tomorrow = today + timedelta(days=1)
        slots = {f'{h:02d}:{m:02d}': (1 if h < 2 else 2) for h in range(24) for m in (0, 30)}
        data = {'date_today': today.isoformat(), 'regions': [{'cpu': 'x', 'schedule': {'1': {
            today.isoformat(): slots, tomorrow.isoformat(): {key: 1 for key in slots}}}}]}
        message = AsyncMock()
        message.text, message.from_user.id = '/schedule 123', 42
        location = {'name': 'Дім', 'schedule_source': 1, 'region': 'x', 'queue': '1'}
        schedules = AsyncMock()
        schedules.get.return_value = (data, datetime.now(timezone.utc), False)
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)):
            await show_schedule(message, object(), schedules)
        message.answer.assert_awaited_once()
        text = message.answer.await_args.args[0]
        self.assertIn('ГРАФІК ВІДКЛЮЧЕНЬ', text)
        self.assertNotIn('Джерело графіка:', text)
        self.assertIn('СЬОГОДНІ', text)
        self.assertIn('❌ Без світла 22 год\n💡 Зі світлом 2 год', text)
        self.assertIn('🟢 00:00 ━ 02:00 (2 год)', text)
        self.assertIn('🔴 02:00 ━ 00:00 (22 год)', text)
        self.assertIn('ЗАВТРА', text)
        self.assertIn('Зі світлом 24 год', text)
        message.answer.reset_mock()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=location)):
            await show_schedule(message, object(), schedules, target_chat_id=-100123)
        self.assertEqual(message.bot.send_message.await_args.args, (-100123, text))
        message.answer.assert_not_awaited()

    async def test_setting_invalid_queue_does_not_update(self):
        message = AsyncMock()
        message.text = "/set_schedule 1 1 test invalid"
        schedules = AsyncMock()
        schedules.get.return_value = ({"regions": [{"cpu": "test", "schedule": {"1.1": {}}}]}, None, False)
        pool = AsyncMock()
        await set_schedule(message, pool, schedules)
        pool.execute.assert_not_awaited()

    async def test_status_shows_observed_totals_across_restart_gap(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from svitlo_bot.monitoring import intervals_from_observations
        end = datetime(2026, 11, 8, 12, tzinfo=timezone.utc)
        start = end - timedelta(hours=3)
        observations = [
            {'state': 'ON', 'observed_at': start, 'valid_until': start + timedelta(hours=1)},
            {'state': 'UNKNOWN', 'observed_at': start + timedelta(hours=1), 'valid_until': start + timedelta(hours=1, minutes=10)},
            {'state': 'OFF', 'observed_at': start + timedelta(hours=1, minutes=10), 'valid_until': end},
        ]
        message = AsyncMock()
        message.text, message.from_user.id = '/status 1', 42
        pool = AsyncMock()
        pool.fetchrow.side_effect = [{'name': 'Дім'}, {'state': 'OFF', 'valid_until': end + timedelta(minutes=1)}]
        pool.fetch.return_value = observations
        with patch('svitlo_bot.__main__.datetime') as clock, patch('svitlo_bot.__main__.reports.period', return_value=(start, end, [], [])):
            clock.now.return_value = end
            await show_status(message, pool)
        text = message.answer.await_args.args[0]
        self.assertIn('Зі світлом: 1 год 00 хв', text)
        self.assertIn('Без світла: 1 год 50 хв', text)
        self.assertIn('Немає даних: 0 год 10 хв', text)
        self.assertEqual(len(intervals_from_observations(observations)), 3)

    async def test_schedule_setup_displays_selected_source(self):
        from unittest.mock import patch
        callback = AsyncMock()
        callback.from_user.id = 42
        callback.data = 'ui:loc:1'
        for source, label in ((1, 'Svitlo Live — новий API'), (3, 'Alerts Energy'), (None, 'не налаштовано')):
            with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім', 'schedule_source': source})):
                await user_buttons(callback, AsyncMock(), object(), AsyncMock())
            self.assertIn(f'Поточне джерело графіка: {label}', callback.message.answer.await_args.args[0])

    async def test_status_hides_unknown_and_expired(self):
        from datetime import datetime, timedelta, timezone
        message = AsyncMock()
        message.text = "/status 1"
        message.from_user.id = 42
        pool = AsyncMock()
        pool.fetchrow.side_effect = [{"name": "Дім"}, {"state": "ON", "valid_until": datetime.now(timezone.utc) - timedelta(seconds=1)}]
        await show_status(message, pool)
        self.assertIn("невідомий", message.answer.await_args.args[0])

if __name__ == "__main__":
    unittest.main()
