"""Calculate observed electricity availability from confirmed intervals."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
UTC = timezone.utc


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime | None
    state: str


@dataclass(frozen=True)
class Statistics:
    on: timedelta
    off: timedelta
    unknown: timedelta
    outages: int
    longest_outage: timedelta

    @property
    def coverage(self) -> float:
        known = self.on + self.off
        total = known + self.unknown
        return known / total if total else 0.0

    @property
    def on_share(self) -> float | None:
        known = self.on + self.off
        return self.on / known if known else None


def day_bounds(day: date) -> tuple[datetime, datetime]:
    return (datetime.combine(day, time.min, KYIV).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time.min, KYIV).astimezone(UTC))


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamps must have a timezone")
    return value.astimezone(UTC)


def calculate(intervals: list[Interval], start: datetime, end: datetime) -> Statistics:
    start, end = _utc(start), _utc(end)
    if end < start:
        raise ValueError("End precedes start")
    normalized = []
    for interval in intervals:
        if interval.state not in ("ON", "OFF", "UNKNOWN"):
            raise ValueError("Invalid state")
        begin = _utc(interval.start)
        finish = _utc(interval.end) if interval.end is not None else None
        if finish is not None and finish <= begin:
            raise ValueError("Invalid interval")
        normalized.append((begin, finish, interval.state))
    normalized.sort(key=lambda interval: interval[0])
    for previous, current in zip(normalized, normalized[1:]):
        if previous[1] is None or previous[1] > current[0]:
            raise ValueError("Overlapping intervals")

    totals = {state: timedelta() for state in ("ON", "OFF", "UNKNOWN")}
    outages = 0
    longest = timedelta()
    off_run = timedelta()
    cursor = start
    previous_state = None
    for begin, finish, state in normalized:
        if finish is not None and finish <= start:
            if finish == start:
                previous_state = state
            continue
        if begin >= end:
            break
        left, right = max(begin, start), min(finish or end, end)
        if left > cursor:
            totals["UNKNOWN"] += left - cursor
            previous_state = "UNKNOWN"
            off_run = timedelta()
        if state == "OFF":
            if begin >= start and begin == cursor and previous_state == "ON":
                outages += 1
            off_run = off_run + right - left if previous_state == "OFF" else right - left
            longest = max(longest, off_run)
        else:
            off_run = timedelta()
        totals[state] += right - left
        cursor, previous_state = right, state
    totals["UNKNOWN"] += end - cursor
    return Statistics(totals["ON"], totals["OFF"], totals["UNKNOWN"], outages, longest)
