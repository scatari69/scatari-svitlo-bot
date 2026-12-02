"""Private address lookup for published DTEK KREM outage notices."""

import asyncio
import base64
import json
import logging
import re
import secrets
from datetime import datetime
from urllib.parse import unquote
from uuid import uuid4

import aiohttp
from cryptography.fernet import InvalidToken

from .schedule_alerts import local_time
from .statistics import KYIV

URL = 'https://www.dtek-krem.com.ua/ua/ajax'
HEADERS = {'User-Agent': 'SvitloBot/1.0', 'Accept': 'application/json, text/javascript, */*; q=0.01',
           'X-Requested-With': 'XMLHttpRequest', 'Origin': 'https://www.dtek-krem.com.ua',
           'Referer': 'https://www.dtek-krem.com.ua/ua/shutdowns'}


def parse_outage(payload, house):
    if not isinstance(payload, dict) or payload.get('result') is not True or payload.get('showCurOutageParam') is not True:
        raise ValueError('Unavailable address information')
    homes = payload.get('data')
    if not isinstance(homes, dict) or house not in homes:
        raise ValueError('House not found')
    entries = homes[house] if isinstance(homes[house], list) else [homes[house]]
    if not entries or any(not isinstance(item, dict) or not isinstance(item.get('sub_type'), str) for item in entries):
        raise ValueError('Invalid address information')
    if any(item.get('cek') for item in entries):
        raise ValueError('Different operator')
    outages = []
    for item in entries:
        reason = item['sub_type'].strip().casefold()
        if not reason:
            continue
        kind = 'emergency' if 'аварійн' in reason or 'екстрен' in reason else 'planned' if 'план' in reason else 'stabilization' if 'стабіліз' in reason else 'other'
        end = item.get('end_date')
        if end:
            try:
                parsed = datetime.strptime(end, '%H:%M %d.%m.%Y')
                instant = local_time(parsed.date(), parsed.strftime('%H:%M'))
                end = instant.isoformat() if instant else None
            except (ValueError, TypeError):
                end = None
        if end and datetime.fromisoformat(end) <= datetime.now(KYIV):
            raise ValueError('DTEK outage information expired')
        outages.append(({'emergency': 3, 'other': 2, 'planned': 1, 'stabilization': 0}[kind], kind, end))
    if not outages:
        return {'kind': 'none', 'end': None}
    _, kind, end = max(outages, key=lambda item: item[0])
    return {'kind': kind, 'end': end}


def notification(location_id, result):
    labels = {'none': 'За даними ДТЕК, повідомлення про відключення завершено.',
              'emergency': 'ДТЕК повідомляє про аварійне або екстрене відключення.',
              'planned': 'ДТЕК повідомляє про планові роботи.',
              'stabilization': 'ДТЕК повідомляє про стабілізаційне відключення.',
              'other': 'ДТЕК повідомляє про відключення.'}
    text = f"⚠️ {labels[result['kind']]}\nОб’єкт №{location_id}"
    if result['end']:
        text += f"\n🕑 Орієнтовне відновлення: {datetime.fromisoformat(result['end']).astimezone(KYIV):%d.%m.%Y %H:%M}"
    return text


async def lookup(session, city, street, house):
    headers = dict(HEADERS)
    async with session.post(URL, data={'method': 'getHomeNum'}, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as response:
        cookie = response.cookies.get('_csrf-dtek-krem')
        match = re.search(r'i:1;s:[0-9]+:"([^"]+)"', unquote(cookie.value)) if cookie else None
        if response.status != 400 or not match:
            raise ValueError('DTEK unavailable')
        token = match.group(1).encode()
        if not 16 <= len(token) <= 256:
            raise ValueError('Invalid DTEK token')
    mask = secrets.token_bytes(len(token))
    headers['X-CSRF-Token'] = base64.urlsafe_b64encode(mask + bytes(a ^ b for a, b in zip(mask, token))).decode()
    form = {'method': 'getHomeNum'}
    for index, (name, value) in enumerate((('city', city), ('street', street), ('updateFact', ''))):
        form[f'data[{index}][name]'], form[f'data[{index}][value]'] = name, value
    async with session.post(URL, data=form, headers=headers, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as response:
        if response.status != 200 or response.content_type != 'application/json':
            raise ValueError('DTEK unavailable')
        return parse_outage(await response.json(), house)


async def run(pool, session, cipher):
    while True:
        row = await pool.fetchrow("""SELECT a.location_id,a.address,a.revision,a.state,l.name
            FROM address_sources a JOIN locations l ON l.id=a.location_id LEFT JOIN users u ON u.id=l.owner_id
            WHERE a.next_check<=now() AND (l.owner_id=174100936 OR u.approved=true)
            ORDER BY a.next_check,a.location_id LIMIT 1""")
        if not row:
            await asyncio.sleep(60)
            continue
        try:
            address = json.loads(cipher.decrypt(bytes(row['address'])))
            result = await lookup(session, address['city'], address['street'], address['house'])
            state = json.dumps(result, sort_keys=True, separators=(',', ':'))
            async with pool.acquire() as conn:
                async with conn.transaction():
                    updated = await conn.fetchval("""UPDATE address_sources SET state=$3,checked_at=now(),next_check=now()+interval '30 minutes'
                        WHERE location_id=$1 AND revision=$2 RETURNING true""", row['location_id'], row['revision'], state)
                    if updated and state != row['state'] and (row['state'] is not None or result['kind'] == 'emergency'):
                        previous = json.loads(row['state']) if row['state'] else {}
                        emergency = result['kind'] == 'emergency' or previous.get('kind') == 'emergency'
                        await conn.execute("""UPDATE notification_queue SET abandoned=true
                            WHERE location_id=$1 AND address_revision IS NOT NULL AND NOT delivered AND NOT abandoned""", row['location_id'])
                        await conn.execute("""INSERT INTO notification_queue(location_id,event_key,chat_id,text,actual_generation,address_revision,emergency_alert)
                            SELECT l.id,$2,r.chat_id,$3,r.schedule_generation,$4,$5 FROM locations l
                            JOIN recipients r ON r.location_id=l.id LEFT JOIN users u ON u.id=r.chat_id
                            LEFT JOIN users owner ON owner.id=l.owner_id
                            WHERE l.id=$1 AND (CASE WHEN $5 THEN l.emergency_notifications ELSE r.schedule_updates END) AND (l.owner_id=174100936 OR owner.approved=true)
                              AND (r.chat_id<0 OR r.chat_id=174100936 OR u.approved=true)""",
                            row['location_id'], 'dtek:' + str(uuid4()), notification(row['location_id'], result), row['revision'], emergency)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, InvalidToken):
            logging.warning('Адресне джерело ДТЕК для об’єкта %s недоступне', row['location_id'])
            await pool.execute("UPDATE address_sources SET next_check=now()+interval '30 minutes' WHERE location_id=$1 AND revision=$2", row['location_id'], row['revision'])
        # One address lookup per process and 30 minutes; retries use the same limit.
        await asyncio.sleep(1800)
