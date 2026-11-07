"""Persist Home Assistant observations for one configured object."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import db
from .homeassistant import observe_forever
from .confirmation import Confirmation


async def run(pool, session, owner_id, location_id, url, token, entity, mapping, refresh_seconds=30, allowed_private=()):
    stream = observe_forever(session, url, token, entity, mapping, allowed_private=allowed_private)
    pending = asyncio.create_task(anext(stream))
    current = None
    confirmation = Confirmation()
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=refresh_seconds)
            if done:
                current = pending.result()
                pending = asyncio.create_task(anext(stream))
            elif current is not None:
                current = {**current, "observed_at": datetime.now(timezone.utc)}
            if current is None:
                continue
            confirmed = confirmation.observe(current)
            if confirmed is None:
                continue
            observed_at = confirmed["observed_at"]
            saved = await db.record_observation(pool, owner_id, location_id, str(uuid4()), "homeassistant",
                                                confirmed["raw"] or "", confirmed["state"], observed_at,
                                                current["observed_at"] + timedelta(seconds=refresh_seconds * 3))
            if not saved:
                raise RuntimeError("Configured Home Assistant location was not found")
    finally:
        pending.cancel()
        with suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending
        await stream.aclose()
