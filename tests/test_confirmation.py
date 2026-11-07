import unittest
from datetime import datetime, timedelta, timezone
from svitlo_bot.confirmation import Confirmation


class ConfirmationTests(unittest.TestCase):
    def test_flapping_is_not_committed_and_transition_keeps_first_time(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        def observation(state, seconds):
            return {'state': state, 'observed_at': start + timedelta(seconds=seconds), 'raw': state}
        c = Confirmation()
        self.assertIsNone(c.observe(observation('ON', 0)))
        self.assertEqual(c.observe(observation('ON', 30))['observed_at'], start)
        self.assertIsNone(c.observe(observation('OFF', 40)))
        self.assertEqual(c.observe(observation('ON', 45))['state'], 'ON')
        self.assertIsNone(c.observe(observation('OFF', 50)))
        confirmed = c.observe(observation('OFF', 80))
        self.assertEqual(confirmed['state'], 'OFF')
        self.assertEqual(confirmed['observed_at'], start + timedelta(seconds=50))

    def test_loss_is_immediate_and_resets_confirmation(self):
        c = Confirmation()
        self.assertIsNone(c.observe({'state': 'ON'}))
        self.assertEqual(c.observe({'state': 'UNKNOWN'})['state'], 'UNKNOWN')
        self.assertIsNone(c.observe({'state': 'ON'}))
