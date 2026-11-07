"""Read a selected Zabbix trigger or item without changing the server."""

import asyncio
from datetime import datetime, timezone
import aiohttp
from .network import validate_origin


class ZabbixError(Exception):
    pass


class ZabbixClient:
    def __init__(self, session, origin, token, allowed_private=()):
        origin = validate_origin(origin, allowed_private)
        self.session, self.url, self.token = session, origin + '/api_jsonrpc.php', token

    async def request(self, method, params):
        async with self.session.post(self.url, json={'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1},
                                     headers={'Authorization': 'Bearer ' + self.token},
                                     timeout=aiohttp.ClientTimeout(total=15), allow_redirects=False) as response:
            if response.status != 200:
                raise ZabbixError('Zabbix HTTP error')
            payload = await response.json(content_type=None)
        if not isinstance(payload, dict) or payload.get('id') != 1 or 'error' in payload or not isinstance(payload.get('result'), list):
            raise ZabbixError('Invalid Zabbix response')
        return payload['result']

    async def sample(self, host_id, mode, target_id, on_value, off_value, max_age=180):
        now = datetime.now(timezone.utc)
        hosts = await self.request('host.get', {'hostids': [host_id], 'output': ['hostid', 'status']})
        if len(hosts) != 1 or not isinstance(hosts[0], dict) or hosts[0].get('status') != '0':
            return {'raw': '', 'state': 'UNKNOWN', 'observed_at': now}
        if mode == 'trigger':
            rows = await self.request('trigger.get', {'hostids': [host_id], 'triggerids': [target_id],
                'output': ['triggerid', 'value', 'state', 'status', 'lastchange'],
                'selectItems': ['itemid', 'lastclock', 'state', 'status']})
        elif mode == 'item':
            rows = await self.request('item.get', {'hostids': [host_id], 'itemids': [target_id],
                'output': ['itemid', 'lastvalue', 'lastclock', 'state', 'status']})
        else:
            raise ValueError('Unsupported Zabbix mode')
        if len(rows) != 1 or not isinstance(rows[0], dict):
            return {'raw': '', 'state': 'UNKNOWN', 'observed_at': now}
        row = rows[0]
        items = row.get('items') if mode == 'trigger' else [row]
        raw = str(row.get('value' if mode == 'trigger' else 'lastvalue', ''))
        try:
            fresh = (row.get('state') == '0' and row.get('status') == '0' and isinstance(items, list) and bool(items)
                     and all(item.get('state') == '0' and item.get('status') == '0'
                             and 0 <= now.timestamp() - int(item.get('lastclock', 0)) <= max_age for item in items))
        except (TypeError, ValueError, AttributeError):
            fresh = False
        state = ('ON' if raw == on_value else 'OFF' if raw == off_value else 'UNKNOWN') if fresh else 'UNKNOWN'
        if mode == 'trigger' and raw == '0' and state == 'ON':
            try:
                # Manual closure alone is not proof; a later item update must re-evaluate the trigger.
                reevaluated = max(int(item['lastclock']) for item in items) > int(row['lastchange']) >= 0
            except (KeyError, TypeError, ValueError):
                reevaluated = False
            if not reevaluated:
                state = 'UNKNOWN'
        return {'raw': raw, 'state': state, 'observed_at': now}


async def observe_forever(client, host_id, mode, target_id, on_value, off_value, interval=30, max_age=180, wake=None):
    while True:
        started = asyncio.get_running_loop().time()
        try:
            yield await client.sample(host_id, mode, target_id, on_value, off_value, max_age)
        except (aiohttp.ClientError, asyncio.TimeoutError, ZabbixError, ValueError):
            yield {'raw': '', 'state': 'UNKNOWN', 'observed_at': datetime.now(timezone.utc)}
        if wake is None:
            await asyncio.sleep(interval)
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            await asyncio.sleep(max(0, interval - (asyncio.get_running_loop().time() - started)))
