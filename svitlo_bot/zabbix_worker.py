from datetime import timedelta
from uuid import uuid4

from . import db
from .zabbix import ZabbixClient, observe_forever
from .confirmation import Confirmation


async def run(pool, session, owner_id, location_id, url, token, host_id, mode, target_id, on_value, off_value, interval=30, max_age=180, allowed_private=(), wake=None):
    client = ZabbixClient(session, url, token, allowed_private)
    confirmation = Confirmation()
    async for observation in observe_forever(client, host_id, mode, target_id, on_value, off_value, interval, max_age, wake):
        confirmed = confirmation.observe(observation)
        if confirmed is None:
            continue
        observed_at = confirmed['observed_at']
        saved = await db.record_observation(pool, owner_id, location_id, str(uuid4()), 'zabbix', confirmed['raw'],
                                            confirmed['state'], observed_at, observation['observed_at'] + timedelta(seconds=interval * 3))
        if not saved:
            raise RuntimeError('Configured Zabbix location was not found')
