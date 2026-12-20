"""ICMP ping monitoring with validated DNS and pinned IP addresses."""

import asyncio
import ipaddress
import socket
import sys
from datetime import datetime, timezone

from .network import _address_allowed


def normalize_host(value):
    value = value.strip()
    if not value or value.startswith('-') or any(char in value for char in '/@?#%') or any(char.isspace() for char in value):
        raise ValueError('Invalid ping host')
    try:
        return str(ipaddress.ip_address(value.strip('[]')))
    except ValueError:
        try:
            host = value.encode('idna').decode('ascii').lower().rstrip('.')
        except UnicodeError as exc:
            raise ValueError('Invalid ping host') from exc
        if (not host or ':' in host or len(host) > 253
                or any(not part or len(part) > 63 or part.startswith('-') or part.endswith('-')
                       or any(not (c.isascii() and (c.isalnum() or c == '-')) for c in part)
                       for part in host.split('.'))):
            raise ValueError('Invalid ping host')
        return host


async def resolve_target(host, allowed_private):
    host = normalize_host(host)
    records = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_DGRAM)
    addresses = {record[4][0] for record in records}
    if not addresses or any(not _address_allowed(address, host in allowed_private) for address in addresses):
        raise ValueError('Ping address is not permitted')
    # Prefer IPv4 when both families exist; validate every resolved address before picking one.
    return sorted(addresses, key=lambda addr: (ipaddress.ip_address(addr).version, addr))[0]


def ping_command(address, timeout=2, platform=None):
    ip = ipaddress.ip_address(address)
    target_platform = platform or sys.platform
    family_flag = '-6' if ip.version == 6 else '-4'
    if target_platform == 'win32':
        return ['ping', family_flag, '-n', '1', '-w', str(max(1, int(timeout * 1000))), str(ip)]
    return ['ping', family_flag, '-n', '-c', '1', '-W', str(max(1, int(timeout))), '--', str(ip)]


async def ping_address(address, timeout=2):
    cmd = ping_command(address, timeout=timeout)
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout + 3)
    except BaseException:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise
    if process.returncode == 0:
        return True
    if process.returncode == 1:
        return False
    raise OSError(f'Ping exited with code {process.returncode}')


async def sample(host, allowed_private, attempts=2, timeout=2):
    now = datetime.now(timezone.utc)
    address = await resolve_target(host, allowed_private)
    for _ in range(max(1, attempts)):
        if await ping_address(address, timeout=timeout):
            return {'raw': f'{address}:up', 'state': 'ON', 'observed_at': now}
    return {'raw': f'{address}:down', 'state': 'OFF', 'observed_at': now}


async def observe_forever(host, allowed_private, interval=30):
    while True:
        try:
            yield await sample(host, allowed_private)
        except (OSError, asyncio.TimeoutError, ValueError, TypeError):
            yield {'raw': '', 'state': 'UNKNOWN', 'observed_at': datetime.now(timezone.utc)}
        await asyncio.sleep(interval)
