from datetime import timedelta
from uuid import uuid4

from . import db
from .snmp import observe_forever
from .confirmation import Confirmation


async def run(pool, owner_id, location_id, host, secret, index, description, name, allowed_private, interval=30):
    confirmation = Confirmation()
    async for observation in observe_forever(host, secret, index, description, name, allowed_private, interval):
        confirmed = confirmation.observe(observation)
        if confirmed is None:
            continue
        observed_at = confirmed['observed_at']
        saved = await db.record_observation(pool, owner_id, location_id, str(uuid4()), 'snmp', confirmed['raw'],
                                            confirmed['state'], observed_at, observation['observed_at'] + timedelta(seconds=interval * 3))
        if not saved:
            raise RuntimeError('Configured SNMP location was not found')
