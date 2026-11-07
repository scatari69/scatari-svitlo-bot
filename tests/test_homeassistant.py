import unittest
from unittest.mock import patch
from unittest.mock import AsyncMock
import asyncio
from datetime import datetime, timedelta, timezone
from svitlo_bot.homeassistant import event_state, map_state, observe_forever
from svitlo_bot import ha_worker


class HomeAssistantTests(unittest.TestCase):
    def test_values_are_explicitly_mapped(self):
        mapping = {"grid": "ON", "not_connected": "OFF", "unavailable": "ON"}
        self.assertEqual(map_state("grid", mapping), "ON")
        self.assertEqual(map_state("not_connected", mapping), "OFF")
        self.assertEqual(map_state("unavailable", mapping), "UNKNOWN")
        self.assertEqual(map_state(None, mapping), "UNKNOWN")
        self.assertEqual(map_state("other", mapping), "UNKNOWN")

    def test_events_ignore_other_entities_and_attribute_only_changes(self):
        event = {"type": "event", "event": {"data": {"entity_id": "sensor.test", "old_state": {"state": "grid"},
                 "new_state": {"state": "grid", "last_changed": "2026-01-01T00:00:00+00:00"}}}}
        self.assertIsNone(event_state(event, "sensor.other"))
        self.assertIsNone(event_state(event, "sensor.test"))
        event["event"]["data"]["new_state"]["state"] = "not_connected"
        self.assertEqual(event_state(event, "sensor.test")["raw"], "not_connected")
        event["event"]["data"]["new_state"] = None
        self.assertIsNone(event_state(event, "sensor.test")["raw"])


class HomeAssistantConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_websocket_disconnect_and_reconnect_resynchronizes(self):
        import aiohttp
        class Frame:
            def __init__(self, value):
                self.type = aiohttp.WSMsgType.TEXT if value else aiohttp.WSMsgType.CLOSED
                self.value = value
            def json(self):
                return self.value
        class Socket:
            def __init__(self, states):
                self.frames = iter(states)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def receive(self, **kwargs): return Frame(next(self.frames, None))
            async def send_json(self, value): pass
        def handshake(value, timestamp):
            return [{'type': 'auth_required'}, {'type': 'auth_ok'}, {'id': 1, 'type': 'result', 'success': True},
                    {'id': 2, 'type': 'result', 'success': True, 'result': [{'entity_id': 'sensor.test', 'state': value, 'last_changed': timestamp}]}]
        sockets = iter([Socket(handshake('grid', '2026-01-01T00:00:00Z')), Socket(handshake('not_connected', '2026-01-01T01:00:00Z'))])
        session = type('Session', (), {'ws_connect': lambda self, *a, **kw: next(sockets)})()
        stream = observe_forever(session, 'https://example.test', 'token', 'sensor.test', {'grid': 'ON', 'not_connected': 'OFF'}, retry_delay=0)
        try:
            self.assertEqual((await anext(stream))['state'], 'ON')
            self.assertEqual((await anext(stream))['state'], 'UNKNOWN')
            self.assertEqual((await anext(stream))['state'], 'OFF')
        finally:
            await stream.aclose()

    async def test_old_event_after_snapshot_is_ignored(self):
        import aiohttp
        from svitlo_bot.homeassistant import observe
        def event(raw, timestamp):
            return {'type': 'event', 'event': {'data': {'entity_id': 'sensor.test', 'old_state': {'state': 'other'}, 'new_state': {'state': raw, 'last_changed': timestamp}}}}
        messages = [{'type': 'auth_required'}, {'type': 'auth_ok'}, {'id': 1, 'type': 'result', 'success': True},
                    {'id': 2, 'type': 'result', 'success': True, 'result': [{'entity_id': 'sensor.test', 'state': 'grid', 'last_changed': '2026-01-01T01:00:00+00:00'}]},
                    event('not_connected', '2026-01-01T00:30:00Z'), event('not_connected', '2026-01-01T02:00:00Z')]
        class Socket:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def send_json(self, value): pass
            async def receive(self, **kwargs):
                return type('Frame', (), {'type': aiohttp.WSMsgType.TEXT, 'json': lambda self: messages.pop(0)})()
        session = type('Session', (), {'ws_connect': lambda self, *a, **kw: Socket()})()
        stream = observe(session, 'https://example.test', 'token', 'sensor.test', {'grid': 'ON', 'not_connected': 'OFF'})
        try:
            self.assertEqual((await anext(stream))['state'], 'ON')
            self.assertEqual((await anext(stream))['state'], 'OFF')
            self.assertFalse(messages)
        finally:
            await stream.aclose()

    async def test_disconnect_becomes_unknown_then_reconnects(self):
        async def broken(*args):
            raise ConnectionError("offline")
            yield

        with patch("svitlo_bot.homeassistant.observe", side_effect=broken) as observe:
            stream = observe_forever(None, "https://example.test", "token", "sensor.test", {}, retry_delay=0)
            self.assertEqual((await anext(stream))["state"], "UNKNOWN")
            self.assertEqual((await anext(stream))["state"], "UNKNOWN")
            self.assertEqual(observe.call_count, 2)
            await stream.aclose()

    async def test_worker_persists_changes_and_expiry(self):
        async def events(*args, **kwargs):
            now = datetime.now(timezone.utc)
            yield {"raw": "grid", "state": "ON", "observed_at": now}
            yield {"raw": "grid", "state": "ON", "observed_at": now + timedelta(seconds=1)}
            yield {"raw": None, "state": "UNKNOWN", "observed_at": now + timedelta(seconds=2)}
            await asyncio.Event().wait()

        saved = AsyncMock(return_value=True)
        with patch("svitlo_bot.ha_worker.observe_forever", events), patch("svitlo_bot.ha_worker.db.record_observation", saved):
            task = asyncio.create_task(ha_worker.run(None, None, 7, 9, "url", "token", "sensor.test", {}, refresh_seconds=10))
            for _ in range(30):
                if saved.await_count >= 2:
                    break
                await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(saved.await_count, 2)
        first, second = (call.args for call in saved.await_args_list)
        self.assertEqual((first[1], first[2], first[6]), (7, 9, "ON"))
        self.assertEqual(second[6], "UNKNOWN")
        self.assertEqual((first[8] - first[7]).total_seconds(), 31)
