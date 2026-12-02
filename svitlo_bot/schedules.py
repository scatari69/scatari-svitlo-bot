"""Fetch and interpret public planned outage schedules."""

import asyncio
import logging
import os
import re
import json
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import aiohttp

URLS = (
    "https://dtek-api.svitlo-proxy.workers.dev/",
    "https://svitlo-proxy.svitlo-proxy.workers.dev/",
    "https://alerts.energy/api/v1/source-registry/areas/",
)


SOURCE_NAMES = {1: "Svitlo Live — новий API", 2: "Svitlo Live — попередній API", 3: "Alerts Energy"}

REGION_ALIASES = {
    'harkivska-oblast': 'kharkivska-oblast',
    'hmelnitska-oblast': 'khmelnytska-oblast',
    'chernigivska-oblast': 'chernihivska-oblast',
    'jitomirska-oblast': 'zhytomyrska-oblast',
}


def schedule_url(source: int, region: str = '') -> str:
    if source != 3:
        return URLS[source - 1]
    area = region.split(':', 1)[0]
    if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', area):
        raise ValueError('Invalid Alerts Energy area')
    return URLS[2] + area + '/shutdowns'


def decode_areas(payload: object) -> dict:
    if not isinstance(payload, list) or not payload:
        raise ValueError('Invalid Alerts Energy areas')
    areas = []
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not row['name'] or not isinstance(row.get('slug'), str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', row['slug']):
            raise ValueError('Invalid Alerts Energy area')
        areas.append({'cpu': row['slug'], 'name_ua': row['name']})
    if len({area['cpu'] for area in areas}) != len(areas):
        raise ValueError('Duplicate Alerts Energy area')
    return {'regions': areas}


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


def decode_alerts(payload: object, area: str) -> dict:
    if not isinstance(payload, list) or not payload:
        raise ValueError("Invalid Alerts Energy response")
    regions = {}
    today = None
    for row in payload:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k] for k in ('initiator', 'queue')):
            raise ValueError("Invalid operator or queue")
        operator, queue = row['initiator'], row['queue']
        region = regions.setdefault(operator, {'cpu': area + ':' + operator, 'name_ua': operator, 'schedule': {}, 'emergency_days': {}})
        if queue in region['schedule']:
            raise ValueError("Duplicate queue")
        days = {}
        for label in ('today', 'tomorrow'):
            try:
                day = date.fromisoformat(row[label + '_date'])
                hours = row[label]
                status = row[label + '_status']
                possible = row.get(label + '_possible', [])
                if not isinstance(hours, list) or len(hours) not in (0, 24) or any(type(v) is not int or v not in (0, 1, 2, 3) for v in hours):
                    raise ValueError("Invalid hours")
                if not isinstance(possible, list) or len(possible) not in (0, 24) or any(type(v) is not int or v not in (0, 1, 2, 3) for v in possible):
                    raise ValueError("Invalid possible hours")
                if status not in ('ScheduleApplies', 'NoShutdowns', 'WaitingForSchedule', 'EmergencyShutdowns'):
                    raise ValueError("Invalid schedule status")
                if label == 'today':
                    if today is not None and today != day:
                        raise ValueError("Inconsistent date")
                    today = day
                elif day != today + timedelta(days=1):
                    raise ValueError("Inconsistent tomorrow")
                if status == 'EmergencyShutdowns':
                    region['emergency_days'].setdefault(queue, []).append(day.isoformat())
                    published = row.get(label + '_published_schedule')
                    if isinstance(published, dict) and published.get('date_slug') == day.isoformat() and published.get('status') in ('ScheduleApplies', 'NoShutdowns'):
                        candidate = published.get('hours')
                        candidate_possible = published.get('possible', [])
                        if (isinstance(candidate, list) and len(candidate) == 24
                                and all(type(v) is int and v in (0, 1, 2, 3) for v in candidate)
                                and isinstance(candidate_possible, list) and len(candidate_possible) in (0, 24)
                                and all(type(v) is int and v in (0, 1, 2, 3) for v in candidate_possible)):
                            hours, possible = candidate, candidate_possible
                if status in ('ScheduleApplies', 'NoShutdowns', 'EmergencyShutdowns') and hours:
                    slots = {}
                    for hour, value in enumerate(hours):
                        for half in (0, 1):
                            off = value == 1 or value == 2 and half == 0 or value == 3 and half == 1
                            uncertain = possible and (possible[hour] == 1 or possible[hour] == 2 and half == 0 or possible[hour] == 3 and half == 1)
                            slots[f'{hour:02d}:{half * 30:02d}'] = 2 if off else 0 if uncertain else 1
                    days[day.isoformat()] = slots
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Invalid Alerts Energy schedule") from exc
        region['schedule'][queue] = days
    return {'date_today': today.isoformat(), 'regions': list(regions.values())}


def region_for(data: dict, region_id: str) -> dict | None:
    regions = data['regions']
    region = next((r for r in regions if isinstance(r, dict) and r.get('cpu') == region_id), None)
    if region is not None:
        return region
    aliases = {**REGION_ALIASES, **{value: key for key, value in REGION_ALIASES.items()}}
    alternate = aliases.get(region_id)
    return next((r for r in regions if isinstance(r, dict) and r.get('cpu') == alternate), None) if alternate else None


def schedule_for(data: dict, region_id: str, queue: str, day: date) -> dict | None:
    region = region_for(data, region_id)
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
    return {"date": day.isoformat(), "emergency": region.get("emergency") is True or day.isoformat() in region.get("emergency_days", {}).get(queue, []),
            "emergency_known": type(region.get('emergency')) is bool or (queue in queues and isinstance(region.get('emergency_days'), dict)),
            "available": any(value != "UNKNOWN" for value in values.values()), "slots": values}


class ScheduleCache:
    def __init__(self, session: aiohttp.ClientSession, ttl: int = 1800):
        self.session = session
        self.ttl = ttl
        self.entries = {}
        self.retry_after = {}
        self.locks = {url: asyncio.Lock() for url in URLS}

    async def get(self, url: str) -> tuple[dict, datetime, bool]:
        alerts = url.startswith(URLS[2])
        area = None
        if alerts:
            suffix = url[len(URLS[2]):]
            if suffix != 'overview':
                match = re.fullmatch(r'([a-z0-9]+(?:-[a-z0-9]+)*)/shutdowns', suffix)
                if not match:
                    raise ValueError('Unsupported schedule source')
                area = match.group(1)
        elif url not in URLS[:2]:
            raise ValueError("Unsupported schedule source")
        async with self.locks[URLS[2] if alerts else url]:
            entry = self.entries.get(url)
            if time.monotonic() < self.retry_after.get(url, 0):
                if entry:
                    return entry['data'], entry['fetched_at'], True
                raise ValueError('Schedule source temporarily unavailable')
            if entry and time.monotonic() - entry["checked"] < self.ttl:
                return entry["data"], entry["fetched_at"], False
            headers = {}
            if alerts:
                key = os.environ.get('ALERTS_ENERGY_API_KEY', '')
                if not key:
                    raise ValueError('Alerts Energy is not configured')
                headers['Authorization'] = 'Bearer ' + key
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
                            logging.warning('Джерело графіка %s знову доступне', 3 if alerts else URLS.index(url) + 1)
                        self.retry_after.pop(url, None)
                        return entry["data"], entry["fetched_at"], False
                    if response.status == 429:
                        retry = response.headers.get('Retry-After', '')
                        try:
                            delay = int(retry) if retry.isascii() and retry.isdigit() else (parsedate_to_datetime(retry) - datetime.now(timezone.utc)).total_seconds()
                            self.retry_after[url] = time.monotonic() + max(self.ttl, delay)
                        except (TypeError, ValueError, OverflowError):
                            pass
                    response.raise_for_status()
                    if response.status != 200:
                        raise ValueError("Unexpected status")
                    payload = await response.json(content_type=None)
                    data = (decode_alerts(payload, area) if area else decode_areas(payload)) if alerts else decode_schedule(payload)
                    entry = {"data": data, "fetched_at": datetime.now(timezone.utc), "checked": time.monotonic(),
                             "etag": response.headers.get("ETag"), "modified": response.headers.get("Last-Modified")}
                    entry['verified_at'] = entry['fetched_at']
                    self.entries[url] = entry
                    if url in self.retry_after:
                        logging.warning('Джерело графіка %s знову доступне', 3 if alerts else URLS.index(url) + 1)
                    self.retry_after.pop(url, None)
                    return data, entry["fetched_at"], False
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logging.warning('Джерело графіка %s недоступне або повернуло некоректні дані', 3 if alerts else URLS.index(url) + 1)
                self.retry_after[url] = max(self.retry_after.get(url, 0), time.monotonic() + self.ttl)
                if entry:
                    return entry["data"], entry["fetched_at"], True
                raise
