"""Fetch and interpret public planned outage schedules."""

import asyncio
import logging
import json
import time
from datetime import date, datetime, timezone

import aiohttp

URLS = (
    "https://dtek-api.svitlo-proxy.workers.dev/",
    "https://svitlo-proxy.svitlo-proxy.workers.dev/",
)


def decode_schedule(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Schedule response is not an object")
    if "body" in payload:
        if not isinstance(payload["body"], str):
            raise ValueError("Invalid body")
        payload = json.loads(payload["body"])
    if not isinstance(payload, dict) or not isinstance(payload.get("regions"), list):
        raise ValueError("Invalid regions")
    try:
        date.fromisoformat(payload["date_today"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid date") from exc
    return payload


def schedule_for(data: dict, region_id: str, queue: str, day: date) -> dict | None:
    region = next((r for r in data["regions"] if isinstance(r, dict) and r.get("cpu") == region_id), None)
    if region is None:
        return None
    schedules = region.get("schedule")
    queues = schedules if isinstance(schedules, dict) else {}
    dates = queues.get(queue)
    slots = dates.get(day.isoformat()) if isinstance(dates, dict) else None
    slots = slots if isinstance(slots, dict) else {}
    def slot_state(label):
        value = slots.get(label)
        return {1: 'ON', 2: 'OFF'}.get(value, 'UNKNOWN') if type(value) is int else 'UNKNOWN'
    values = {f"{hour:02d}:{minute:02d}": slot_state(f"{hour:02d}:{minute:02d}")
              for hour in range(24) for minute in (0, 30)}
    return {"date": day.isoformat(), "emergency": region.get("emergency") is True,
            "available": any(value != "UNKNOWN" for value in values.values()), "slots": values}


class ScheduleCache:
    def __init__(self, session: aiohttp.ClientSession, ttl: int = 1800):
        self.session = session
        self.ttl = ttl
        self.entries = {}
        self.retry_after = {}
        self.locks = {url: asyncio.Lock() for url in URLS}

    async def get(self, url: str) -> tuple[dict, datetime, bool]:
        if url not in self.locks:
            raise ValueError("Unsupported schedule source")
        async with self.locks[url]:
            entry = self.entries.get(url)
            if time.monotonic() < self.retry_after.get(url, 0):
                if entry:
                    return entry['data'], entry['fetched_at'], True
                raise ValueError('Schedule source temporarily unavailable')
            if entry and time.monotonic() - entry["checked"] < self.ttl:
                return entry["data"], entry["fetched_at"], False
            headers = {}
            if entry:
                if entry.get("etag"):
                    headers["If-None-Match"] = entry["etag"]
                if entry.get("modified"):
                    headers["If-Modified-Since"] = entry["modified"]
            try:
                async with self.session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as response:
                    if response.status == 304 and entry:
                        entry["checked"] = time.monotonic()
                        entry["verified_at"] = datetime.now(timezone.utc)
                        if url in self.retry_after:
                            logging.warning('Джерело графіка %s знову доступне', URLS.index(url) + 1)
                        self.retry_after.pop(url, None)
                        return entry["data"], entry["fetched_at"], False
                    response.raise_for_status()
                    if response.status != 200:
                        raise ValueError("Unexpected status")
                    data = decode_schedule(await response.json(content_type=None))
                    entry = {"data": data, "fetched_at": datetime.now(timezone.utc), "checked": time.monotonic(),
                             "etag": response.headers.get("ETag"), "modified": response.headers.get("Last-Modified")}
                    entry['verified_at'] = entry['fetched_at']
                    self.entries[url] = entry
                    if url in self.retry_after:
                        logging.warning('Джерело графіка %s знову доступне', URLS.index(url) + 1)
                    self.retry_after.pop(url, None)
                    return data, entry["fetched_at"], False
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logging.warning('Джерело графіка %s недоступне або повернуло некоректні дані', URLS.index(url) + 1)
                self.retry_after[url] = time.monotonic() + self.ttl
                if entry:
                    return entry["data"], entry["fetched_at"], True
                raise
