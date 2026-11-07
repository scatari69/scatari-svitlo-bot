"""Convert ordered observations to bounded, non-overlapping intervals."""

from .statistics import Interval


def intervals_from_observations(observations):
    observations = sorted(observations, key=lambda row: row["observed_at"])
    intervals = []
    for index, row in enumerate(observations):
        start = row["observed_at"]
        end = row["valid_until"]
        if end <= start:
            raise ValueError("Observation expiration must follow its timestamp")
        if index + 1 < len(observations):
            next_start = observations[index + 1]["observed_at"]
            if next_start <= start:
                raise ValueError("Ambiguous observation timestamps")
            end = min(end, next_start)
        intervals.append(Interval(start, end, row["state"]))
    return intervals


async def power_intervals(pool, owner_id, location_id, start, end):
    from . import db
    observations = await db.observation_history(pool, owner_id, location_id, start, end)
    return intervals_from_observations(observations)
