"""Read one Home Assistant entity over the WebSocket API."""

import asyncio
from datetime import datetime, timezone
import aiohttp
from .network import validate_origin


def map_state(value, mapping):
    if not isinstance(value, str) or value in ("unknown", "unavailable"):
        return "UNKNOWN"
    state = mapping.get(value, "UNKNOWN")
    return state if state in ("ON", "OFF") else "UNKNOWN"


def event_state(message, entity_id):
    if message.get("type") != "event":
        return None
    event = message.get("event")
    data = event.get("data") if isinstance(event, dict) else None
    if not isinstance(data, dict) or data.get("entity_id") != entity_id:
        return None
    new_state = data.get("new_state")
    old_state = data.get("old_state")
    raw = new_state.get("state") if isinstance(new_state, dict) else None
    if isinstance(old_state, dict) and isinstance(new_state, dict) and old_state.get("state") == raw:
        return None
    return {"raw": raw, "state_at": new_state.get("last_changed") if isinstance(new_state, dict) else None}


def event_time(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo is not None and result.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


async def _message(ws, timeout=60):
    message = await ws.receive(timeout=timeout)
    if message.type != aiohttp.WSMsgType.TEXT:
        raise ConnectionError("Home Assistant WebSocket disconnected")
    data = message.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid Home Assistant message")
    return data


async def observe(session, base_url, token, entity_id, mapping, allowed_private=()):
    """Yield fresh states until disconnected; caller handles reconnection and persistence.

    Initial state is timestamped when confirmed, so downtime is never backfilled.
    """
    origin = validate_origin(base_url, allowed_private)
    async with session.ws_connect(f"wss://{origin[len('https://'):]}/api/websocket", heartbeat=25, timeout=aiohttp.ClientWSTimeout(ws_receive=None)) as ws:
        if (await _message(ws)).get("type") != "auth_required":
            raise ValueError("Unexpected authentication response")
        await ws.send_json({"type": "auth", "access_token": token})
        if (await _message(ws)).get("type") != "auth_ok":
            raise PermissionError("Home Assistant authentication failed")
        await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
        response = await _message(ws)
        if response.get("id") != 1 or not response.get("success"):
            raise ValueError("Home Assistant subscription failed")
        await ws.send_json({"id": 2, "type": "get_states"})
        pending = []
        while True:
            response = await _message(ws)
            if response.get("id") == 2 and response.get("type") == "result":
                if not response.get("success") or not isinstance(response.get("result"), list):
                    raise ValueError("Home Assistant state lookup failed")
                states = response["result"]
                break
            if event_state(response, entity_id) is not None:
                pending.append(response)
                if len(pending) > 1000:
                    raise ValueError("Too many pending state changes")
        entity = next((s for s in states if isinstance(s, dict) and s.get("entity_id") == entity_id), None)
        raw = entity.get("state") if entity else None
        snapshot_at = event_time(entity.get("last_changed")) if entity else None
        if snapshot_at is None:
            raw = None
        confirmed_at = datetime.now(timezone.utc)
        yield {"raw": raw, "state": map_state(raw, mapping), "observed_at": confirmed_at}
        while True:
            response = pending.pop(0) if pending else await _message(ws, timeout=None)
            event = event_state(response, entity_id)
            if not event:
                continue
            occurred = event_time(event['state_at'])
            if occurred is not None and snapshot_at is not None and occurred <= snapshot_at:
                continue
            if occurred is not None:
                snapshot_at = occurred
            # Missing timestamps cannot establish a trustworthy power state.
            raw = event['raw'] if occurred is not None else None
            yield {"raw": raw, "state": map_state(raw, mapping), "observed_at": datetime.now(timezone.utc)}


async def observe_forever(session, base_url, token, entity_id, mapping, retry_delay=10, allowed_private=()):
    while True:
        try:
            async for observation in observe(session, base_url, token, entity_id, mapping, allowed_private):
                yield observation
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, PermissionError, ValueError):
            yield {"raw": None, "state": "UNKNOWN", "observed_at": datetime.now(timezone.utc)}
            await asyncio.sleep(retry_delay)
