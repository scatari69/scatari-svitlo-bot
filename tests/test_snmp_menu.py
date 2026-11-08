import json
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from svitlo_bot.__main__ import receive_snmp_community, snmp_buttons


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


class SnmpMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_community_deleted_and_encrypted(self):
        message = AsyncMock()
        message.text = 'private-community'
        state = State({'location_id': 5, 'snmp_host': 'router.example'})
        cipher = Fernet(Fernet.generate_key())
        with patch('svitlo_bot.__main__.snmp.interfaces', AsyncMock(return_value=[{'index': 2, 'description': 'WAN'}])):
            await receive_snmp_community(message, state, cipher, [])
        message.delete.assert_awaited_once()
        self.assertNotIn('private-community', str(state.data))
        self.assertEqual(json.loads(cipher.decrypt(state.data['snmp_secret'].encode()))['community'], 'private-community')
        self.assertEqual(state.data['snmp_interfaces'][0]['index'], 2)

    async def test_selection_is_saved_only_for_owner(self):
        callback = AsyncMock()
        callback.data = 'sn:interface:0'
        callback.from_user.id = 77
        state = State({'location_id': 5, 'snmp_host': 'router.example', 'snmp_secret': 'encrypted',
                       'snmp_interfaces': [{'index': 2, 'description': 'WAN'}]})
        cipher = Fernet(Fernet.generate_key())
        state.data['snmp_secret'] = cipher.encrypt(json.dumps({'version': '2c', 'community': 'test'}).encode()).decode()
        with patch('svitlo_bot.__main__.db.set_monitoring_source', AsyncMock(return_value=True)) as save, patch('svitlo_bot.__main__.snmp.identity', AsyncMock(return_value=('WAN', 'eth0'))):
            await snmp_buttons(callback, state, object(), cipher, [])
        self.assertEqual(save.await_args.args[1:4], (77, 5, 'snmp'))
        self.assertEqual(save.await_args.args[4]['index'], 2)
