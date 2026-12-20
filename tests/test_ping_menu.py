import unittest
from unittest.mock import AsyncMock, patch

from svitlo_bot.__main__ import ping_buttons, receive_ping_host, user_buttons


class State:
    def __init__(self, data=None):
        self.data = data or {}
        self.state = None

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def get_data(self):
        return self.data.copy()

    async def set_state(self, value):
        self.state = value

    async def clear(self):
        self.data.clear()
        self.state = None


class PingMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_menu_includes_ping_option(self):
        callback = AsyncMock()
        callback.data = 'ui:objectsources:42'
        callback.from_user.id = 777
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.db.monitoring_source_status', AsyncMock(return_value=None)):
            await user_buttons(callback, State(), object(), object())
        actions = [row[0].callback_data for row in callback.message.answer.await_args.kwargs['reply_markup'].inline_keyboard]
        self.assertIn('pg:loc:42', actions)

    async def test_ping_button_checks_owner_and_prompts_for_host(self):
        callback = AsyncMock()
        callback.data = 'pg:loc:5'
        callback.from_user.id = 77
        state = State()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await ping_buttons(callback, state, object())
        self.assertIsNone(state.state)

        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})):
            await ping_buttons(callback, state, object())
        self.assertEqual(state.data['location_id'], 5)
        self.assertIsNotNone(state.state)

    async def test_receive_ping_host_saves_for_owner_even_when_offline(self):
        message = AsyncMock()
        message.text = 'Router.Example.'
        message.from_user.id = 77
        state = State({'location_id': 5})
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.ping.resolve_target', AsyncMock(return_value='93.184.216.34')), \
             patch('svitlo_bot.__main__.ping.sample', AsyncMock(return_value={'state': 'OFF', 'raw': '93.184.216.34:down'})), \
             patch('svitlo_bot.__main__.db.set_monitoring_source', AsyncMock(return_value=True)) as save:
            await receive_ping_host(message, state, object(), [])
        self.assertEqual(save.await_args.args[1:], (77, 5, 'ping', {'host': 'router.example'}, b''))
        self.assertIn('Ping збережено', message.answer.await_args.args[0])
        self.assertIn('не відповідає', message.answer.await_args.args[0])
        self.assertEqual(state.data, {})

    async def test_receive_ping_host_rejects_disallowed_and_supports_cancel(self):
        message = AsyncMock()
        message.text = '192.168.1.1'
        message.from_user.id = 77
        state = State({'location_id': 5})
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'name': 'Дім'})), \
             patch('svitlo_bot.__main__.ping.resolve_target', AsyncMock(side_effect=ValueError('not permitted'))), \
             patch('svitlo_bot.__main__.db.set_monitoring_source', AsyncMock()) as save:
            await receive_ping_host(message, state, object(), [])
        save.assert_not_awaited()
        self.assertIn('заборонена', message.answer.await_args.args[0])

        message.text = 'Скасувати'
        await receive_ping_host(message, state, object(), [])
        self.assertEqual(state.data, {})
        self.assertIn('Скасовано', message.answer.await_args.args[0])
