"""Run one encrypted, user-configured monitoring source per object."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from . import db, ha_worker, ping, ping_worker, snmp_worker, zabbix_worker
from .network import validate_origin


async def run(pool, session, cipher, allowed_origins, interval=5, ha_session=None, ha_allowed=(), snmp_allowed=(), zabbix_wakes=None, ping_allowed=()):
    tasks = {}
    try:
        while True:
            rows = await db.active_monitoring_sources(pool)
            desired = {row['location_id']: row for row in rows if row['kind'] in ('zabbix', 'homeassistant', 'snmp', 'ping')}
            for location_id, (revision, task, owner_id, kind) in list(tasks.items()):
                row = desired.get(location_id)
                if not row or row['revision'] != revision or task.done():
                    if task.done() and not task.cancelled():
                        logging.warning('Моніторинг об’єкта %s завершився; буде перезапущено', location_id)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del tasks[location_id]
                    if zabbix_wakes is not None:
                        zabbix_wakes.pop(location_id, None)
                    now = datetime.now(timezone.utc)
                    await db.record_observation(pool, owner_id, location_id, str(uuid4()), kind, '', 'UNKNOWN', now, now + timedelta(seconds=1))
            for location_id, row in desired.items():
                if location_id in tasks:
                    continue
                try:
                    settings = json.loads(row['settings']) if isinstance(row['settings'], str) else row['settings']
                    if row['kind'] == 'ping':
                        host = ping.normalize_host(settings['host'])
                        now = datetime.now(timezone.utc)
                        await db.record_observation(pool, row['owner_id'], location_id, str(uuid4()), 'ping', '', 'UNKNOWN', now, now + timedelta(seconds=1))
                        task = asyncio.create_task(ping_worker.run(pool, row['owner_id'], location_id, host, ping_allowed))
                    else:
                        if cipher is None:
                            raise ValueError('Encryption key is required')
                        token = cipher.decrypt(bytes(row['secret'])).decode('utf-8')
                        allowed = allowed_origins if row['kind'] == 'zabbix' else ha_allowed
                        if row['kind'] != 'snmp':
                            validate_origin(settings['url'], allowed)
                        now = datetime.now(timezone.utc)
                        await db.record_observation(pool, row['owner_id'], location_id, str(uuid4()), row['kind'], '', 'UNKNOWN', now, now + timedelta(seconds=1))
                        if row['kind'] == 'zabbix':
                            wake = asyncio.Event()
                            if zabbix_wakes is not None:
                                zabbix_wakes[location_id] = wake
                            task = asyncio.create_task(zabbix_worker.run(pool, session, row['owner_id'], location_id,
                                settings['url'], token, settings['host_id'], settings['mode'], settings['target_id'],
                                settings['on_value'], settings['off_value'], allowed_private=allowed, wake=wake))
                        elif row['kind'] == 'homeassistant':
                            task = asyncio.create_task(ha_worker.run(pool, ha_session, row['owner_id'], location_id,
                                settings['url'], token, settings['entity_id'],
                                {settings['on_value']: 'ON', settings['off_value']: 'OFF'}, allowed_private=allowed))
                        else:
                            task = asyncio.create_task(snmp_worker.run(pool, row['owner_id'], location_id,
                                settings['host'], json.loads(token), int(settings['index']), settings['description'], settings['name'], snmp_allowed))
                    tasks[location_id] = (row['revision'], task, row['owner_id'], row['kind'])
                except (KeyError, TypeError, ValueError, InvalidToken, UnicodeDecodeError):
                    logging.warning('Не вдалося запустити налаштоване джерело об’єкта %s', location_id)
            await asyncio.sleep(interval)
    finally:
        for _, task, _, _ in tasks.values():
            task.cancel()
        await asyncio.gather(*(task for _, task, _, _ in tasks.values()), return_exceptions=True)


def cipher_from_env(value):
    try:
        return Fernet(value.encode('ascii'))
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise ValueError('Невірний ключ SOURCE_ENCRYPTION_KEY') from exc
