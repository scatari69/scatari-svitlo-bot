import json
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from svitlo_bot.__main__ import list_ha_entities, receive_ha_off, receive_ha_token, ha_buttons


class State:
    def __init__(self, data=None):
        self.data = data or {}
    async def update_data(self, **kwargs):
        self.data.update(kwargs)
    async def get_data(self):
        return self.data.copy()
    async def set_state(self, value):
        pass
    async def clear(self):
        self.data.clear()


class Response:
    status = 200
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    async def json(self, **kwargs):
        return [{'entity_id': 'sensor.victron', 'state': 'grid', 'attributes': {'friendly_name': 'Мережа'}}]


class HomeAssistantMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_entity_list_is_bounded_and_search_covers_all_entities(self):
        message = AsyncMock()
        cipher = Fernet(Fernet.generate_key())
        state = State({'location_id': 5, 'ha_url': 'https://example.test', 'ha_secret': cipher.encrypt(b'token').decode()})
        rows = [{'entity_id': f'sensor.entity_{i:03}', 'state': 'on',
                 'attributes': {'friendly_name': 'Дуже довга назва ' * 20}} for i in range(200)]
        response = Response()
        response.json = AsyncMock(return_value=rows)
        session = AsyncMock()
        session.get = lambda *args, **kwargs: response
        await list_ha_entities(message, state, await state.get_data(), cipher, session, [])
        keyboard = message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual(len(keyboard), 12)
        self.assertTrue(all(len(row[0].text) <= 50 for row in keyboard))
        self.assertEqual(len(state.data['ha_entities']), 10)
        await list_ha_entities(message, state, await state.get_data(), cipher, session, [], 'entity_199')
        self.assertEqual(state.data['ha_entities'], ['sensor.entity_199'])

    async def test_token_deleted_and_entities_discovered(self):
        message = AsyncMock()
        message.text = 'secret-token'
        state = State({'location_id': 5, 'ha_url': 'https://example.test'})
        cipher = Fernet(Fernet.generate_key())
        session = AsyncMock()
        session.get = lambda *args, **kwargs: Response()
        await receive_ha_token(message, state, cipher, session, [])
        message.delete.assert_awaited_once()
        self.assertNotIn('secret-token', str(state.data))
        self.assertEqual(cipher.decrypt(state.data['ha_secret'].encode()), b'secret-token')
        self.assertEqual(state.data['ha_entities'], ['sensor.victron'])
        self.assertEqual(state.data['ha_values'], ['grid'])

    async def test_mapping_rejects_unavailable_and_saves_owner(self):
        message = AsyncMock()
        message.from_user.id = 77
        context = {'location_id': 5, 'ha_url': 'https://example.test', 'ha_entity_id': 'sensor.victron',
                   'ha_on': 'grid', 'ha_secret': 'encrypted'}
        state = State(context.copy())
        with patch('svitlo_bot.__main__.db.set_monitoring_source', AsyncMock(return_value=True)) as save:
            message.text = 'unavailable'
            await receive_ha_off(message, state, object())
            save.assert_not_awaited()
            message.text = 'not_connected'
            await receive_ha_off(message, state, object())
        self.assertEqual(save.await_args.args[1:4], (77, 5, 'homeassistant'))
        self.assertEqual(save.await_args.args[4]['off_value'], 'not_connected')

    async def test_foreign_object_is_rejected(self):
        callback = AsyncMock()
        callback.data = 'ha:loc:5'
        callback.from_user.id = 77
        state = State()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await ha_buttons(callback, state, object(), object(), object(), [])
        self.assertNotIn('location_id', state.data)
