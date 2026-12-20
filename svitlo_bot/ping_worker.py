from datetime import timedelta
from uuid import uuid4

from . import db
from .confirmation import Confirmation
from .ping import observe_forever


async def run(pool, owner_id, location_id, host, allowed_private, interval=30):
    confirmation = Confirmation()
    async for observation in observe_forever(host, allowed_private, interval):
        confirmed = confirmation.observe(observation)
        if confirmed is None:
            continue
        observed_at = confirmed['observed_at']
        saved = await db.record_observation(
            pool,
            owner_id,
            location_id,
            str(uuid4()),
            'ping',
            confirmed['raw'],
            confirmed['state'],
            observed_at,
            observation['observed_at'] + timedelta(seconds=interval * 3),
        )
        if not saved:
            raise RuntimeError('Configured Ping location was not found')
