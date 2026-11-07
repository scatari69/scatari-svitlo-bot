"""SNMP interface monitoring with validated DNS and pinned IP addresses."""

import asyncio
import ipaddress
import socket
from datetime import datetime, timezone

from pysnmp import error as snmp_error
from pysnmp.proto.rfc1905 import EndOfMibView, NoSuchInstance, NoSuchObject
from pysnmp.hlapi.v3arch.asyncio import (CommunityData, ContextData, ObjectIdentity, ObjectType, SnmpEngine,
    Udp6TransportTarget, UdpTransportTarget, UsmUserData, get_cmd, walk_cmd,
    usmAesCfb128Protocol, usmHMACSHAAuthProtocol)

from .network import _address_allowed

IF_DESCR = '1.3.6.1.2.1.2.2.1.2'
IF_ADMIN = '1.3.6.1.2.1.2.2.1.7'
IF_OPER = '1.3.6.1.2.1.2.2.1.8'
IF_NAME = '1.3.6.1.2.1.31.1.1.1.1'


def valid_values(bindings):
    return all(value.hasValue() and not isinstance(value, (NoSuchInstance, NoSuchObject, EndOfMibView)) for _, value in bindings)


def normalize_host(value):
    value = value.strip()
    if not value or any(char in value for char in '/@?#%'):
        raise ValueError('Invalid SNMP host')
    try:
        return str(ipaddress.ip_address(value.strip('[]')))
    except ValueError:
        try:
            host = value.encode('idna').decode('ascii').lower().rstrip('.')
        except UnicodeError as exc:
            raise ValueError('Invalid SNMP host') from exc
        if not host or ':' in host or any(not part or len(part) > 63 for part in host.split('.')) or len(host) > 253:
            raise ValueError('Invalid SNMP host')
        return host


async def resolve_target(host, allowed_private):
    host = normalize_host(host)
    records = await asyncio.get_running_loop().getaddrinfo(host, 161, type=socket.SOCK_DGRAM)
    addresses = {record[4][0] for record in records}
    if not addresses or any(not _address_allowed(address, host in allowed_private) for address in addresses):
        raise ValueError('SNMP address is not permitted')
    # shortcut: use one validated address per poll, retry other addresses if failover is needed.
    return sorted(addresses)[0]


def credentials(secret):
    if secret.get('version') == '2c' and secret.get('community'):
        return CommunityData(secret['community'], mpModel=1)
    if secret.get('version') == '3' and all(secret.get(key) for key in ('username', 'auth', 'privacy')):
        return UsmUserData(secret['username'], secret['auth'], secret['privacy'],
                           authProtocol=usmHMACSHAAuthProtocol, privProtocol=usmAesCfb128Protocol)
    raise ValueError('Invalid SNMP credentials')


async def transport(host, allowed_private):
    address = await resolve_target(host, allowed_private)
    target = Udp6TransportTarget if ':' in address else UdpTransportTarget
    return await target.create((address, 161), timeout=3, retries=1)


async def interfaces(host, secret, allowed_private):
    engine = SnmpEngine()
    try:
        target = await transport(host, allowed_private)
        found = []
        async for indication, status, _, bindings in walk_cmd(engine, credentials(secret), target, ContextData(),
                                                               ObjectType(ObjectIdentity(IF_DESCR)), lexicographicMode=False, lookupMib=False):
            if indication or status:
                raise ValueError('SNMP query failed')
            for oid, value in bindings:
                index = int(oid[-1])
                label = value.prettyPrint()
                if index > 0 and label:
                    found.append({'index': index, 'description': label})
            if len(found) >= 99:
                break
        return found
    finally:
        engine.close_dispatcher()


async def identity(host, secret, index, allowed_private):
    engine = SnmpEngine()
    try:
        target = await transport(host, allowed_private)
        indication, status, _, bindings = await get_cmd(engine, credentials(secret), target, ContextData(),
            *(ObjectType(ObjectIdentity(f'{oid}.{index}')) for oid in (IF_DESCR, IF_NAME)), lookupMib=False)
        if indication or status or len(bindings) != 2 or not valid_values(bindings):
            raise ValueError('SNMP interface identity is unavailable')
        description, name = (value.prettyPrint() for _, value in bindings)
        if not description or not name:
            raise ValueError('SNMP interface identity is unavailable')
        return description, name
    finally:
        engine.close_dispatcher()


async def sample(host, secret, index, expected_description, expected_name, allowed_private):
    engine = SnmpEngine()
    now = datetime.now(timezone.utc)
    try:
        if not isinstance(index, int) or index <= 0:
            raise ValueError('Invalid interface index')
        target = await transport(host, allowed_private)
        indication, status, _, bindings = await get_cmd(engine, credentials(secret), target, ContextData(),
            *(ObjectType(ObjectIdentity(f'{oid}.{index}')) for oid in (IF_DESCR, IF_NAME, IF_ADMIN, IF_OPER)), lookupMib=False)
        if indication or status or len(bindings) != 4 or not valid_values(bindings):
            raise ValueError('SNMP query failed')
        description = bindings[0][1].prettyPrint()
        name = bindings[1][1].prettyPrint()
        admin, oper = int(bindings[2][1]), int(bindings[3][1])
        state = ('ON' if oper == 1 else 'OFF' if oper == 2 else 'UNKNOWN') if admin == 1 and description == expected_description and name == expected_name else 'UNKNOWN'
        return {'raw': f'{admin}/{oper}', 'state': state, 'observed_at': now}
    finally:
        engine.close_dispatcher()


async def observe_forever(host, secret, index, description, name, allowed_private, interval=30):
    while True:
        try:
            yield await sample(host, secret, index, description, name, allowed_private)
        except (OSError, asyncio.TimeoutError, ValueError, TypeError, snmp_error.PySnmpError):
            yield {'raw': '', 'state': 'UNKNOWN', 'observed_at': datetime.now(timezone.utc)}
        await asyncio.sleep(interval)
