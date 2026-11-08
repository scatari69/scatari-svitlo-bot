import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from svitlo_bot.__main__ import receive_zabbix_token, receive_zabbix_url, save_zabbix_source, zabbix_buttons


class State:
    def __init__(self, data=None):
        self.data = data or {}
    async def update_data(self, **values):
        self.data.update(values)
    async def get_data(self):
        return self.data.copy()
    async def set_state(self, value):
        pass
    async def clear(self):
        self.data.clear()


class ZabbixMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_and_delete_require_owned_source_and_delete_confirmation(self):
        callback = AsyncMock()
        callback.from_user.id = 77
        state = State()
        with patch('svitlo_bot.__main__.db.monitoring_source_status', AsyncMock(return_value={'paused': False})) as status, \
             patch('svitlo_bot.__main__.db.pause_monitoring_source', AsyncMock()) as pause, \
             patch('svitlo_bot.__main__.db.remove_monitoring_source', AsyncMock(return_value=True)) as remove:
            callback.data = 'zb:stop:5'
            await zabbix_buttons(callback, state, object(), object(), [], object())
            self.assertEqual(pause.await_args.args[1:], (77, 5, True))
            callback.data = 'zb:resume:5'
            await zabbix_buttons(callback, state, object(), object(), [], object())
            self.assertEqual(pause.await_args.args[1:], (77, 5, False))
            callback.data = 'zb:delete:5'
            await zabbix_buttons(callback, state, object(), object(), [], object())
            remove.assert_not_awaited()
            callback.data = 'zb:confirmdelete:5'
            await zabbix_buttons(callback, state, object(), object(), [], object())
            remove.assert_awaited_once()
            status.return_value = None
            await zabbix_buttons(callback, state, object(), object(), [], object())
            remove.assert_awaited_once()

    async def test_token_is_deleted_and_encrypted_before_state_storage(self):
        message = AsyncMock()
        message.text = 'private-token'
        state = State({'location_id': 5, 'zabbix_url': 'https://example.test'})
        cipher = Fernet(Fernet.generate_key())
        client = SimpleNamespace(request=AsyncMock(return_value=[{'hostid': '1', 'name': 'Host', 'interfaces': []}]))
        with patch('svitlo_bot.__main__.ZabbixClient', return_value=client):
            await receive_zabbix_token(message, state, cipher, object(), [])
        message.delete.assert_awaited_once()
        self.assertNotIn('private-token', str(state.data))
        self.assertEqual(cipher.decrypt(state.data['zabbix_secret'].encode()), b'private-token')
        self.assertEqual(state.data['zabbix_hosts'], ['1'])

    async def test_foreign_object_cannot_be_configured(self):
        callback = AsyncMock()
        callback.data = 'zb:loc:5'
        callback.from_user.id = 77
        state = State()
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value=None)):
            await zabbix_buttons(callback, state, object(), object(), ['https://example.test'], object())
        self.assertNotIn('location_id', state.data)

    async def test_user_can_enter_public_origin_but_not_private_without_permission(self):
        message = AsyncMock()
        message.from_user.id = 77
        state = State({'location_id': 5})
        with patch('svitlo_bot.__main__.db.get_location', AsyncMock(return_value={'id': 5})):
            message.text = 'https://example.test/'
            await receive_zabbix_url(message, state, object(), [])
            self.assertEqual(state.data['zabbix_url'], 'https://example.test')
            message.text = 'https://192.168.1.10'
            await receive_zabbix_url(message, state, object(), [])
            self.assertEqual(state.data['zabbix_url'], 'https://example.test')
            await receive_zabbix_url(message, state, object(), ['https://192.168.1.10'])
            self.assertEqual(state.data['zabbix_url'], 'https://192.168.1.10')

    async def test_save_checks_owner_and_preserves_encrypted_secret(self):
        message = AsyncMock()
        message.from_user.id = 77
        state = State()
        context = {'location_id': 5, 'zabbix_url': 'https://example.test', 'zabbix_host_id': '1', 'zabbix_mode': 'trigger', 'zabbix_target_id': '2', 'zabbix_secret': 'encrypted'}
        with patch('svitlo_bot.__main__.db.set_monitoring_source', AsyncMock(return_value=True)) as save:
            await save_zabbix_source(message, state, object(), context, '0', '1')
        self.assertEqual(save.await_args.args[1:4], (77, 5, 'zabbix'))
        self.assertEqual(save.await_args.args[-1], b'encrypted')
