import unittest
from datetime import datetime, timedelta

from svitlo_bot.dtek_address import notification, parse_outage
from svitlo_bot.statistics import KYIV


class AddressTests(unittest.TestCase):
    def test_emergency_and_restoration_are_sanitized(self):
        future = (datetime.now(KYIV) + timedelta(days=2)).replace(hour=0, minute=30, second=0, microsecond=0)
        payload = {'result': True, 'showCurOutageParam': True, 'data': {'7': {
            'sub_type': 'Аварійне відключення біля приватної адреси', 'end_date': future.strftime('%H:%M %d.%m.%Y'), 'cek': None}}}
        result = parse_outage(payload, '7')
        self.assertEqual(result['kind'], 'emergency')
        self.assertEqual(datetime.fromisoformat(result['end']), future)
        message = notification(3, result)
        self.assertIn(future.strftime('%d.%m.%Y %H:%M'), message)
        self.assertNotIn('приватної адреси', message)
        self.assertNotIn('№7', message)

    def test_missing_or_hidden_data_never_means_restoration(self):
        for payload in ({'result': True, 'showCurOutageParam': False, 'data': {'7': {'sub_type': ''}}},
                        {'result': True, 'showCurOutageParam': True, 'data': {}},
                        {'result': True, 'showCurOutageParam': True, 'data': {'7': {'sub_type': '', 'cek': 1}}}):
            with self.assertRaises(ValueError):
                parse_outage(payload, '7')
        self.assertEqual(parse_outage({'result': True, 'showCurOutageParam': True,
                                      'data': {'7': {'sub_type': '', 'cek': None}}}, '7')['kind'], 'none')
