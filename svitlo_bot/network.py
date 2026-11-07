"""Validate Zabbix endpoints and their resolved IP addresses."""

import ipaddress
import socket
from urllib.parse import urlsplit

from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
import aiohttp


def normalize_origin(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.lower() != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError('Invalid HTTPS origin')
        host = parsed.hostname.encode('idna').decode('ascii').lower().rstrip('.')
        port = parsed.port or 443
        if not host or not 1 <= port <= 65535 or '%' in host:
            raise ValueError('Invalid host or port')
        label = f'[{host}]' if ':' in host else host
        return f'https://{label}' + (f':{port}' if port != 443 else '')
    except (UnicodeError, ValueError) as exc:
        raise ValueError('Invalid HTTPS origin') from exc


def _address_allowed(address, private_allowed=False):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    return ip.is_global or (private_allowed and ip.is_private)


def validate_origin(value, allowed_private=()):
    origin = normalize_origin(value)
    host = urlsplit(origin).hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return origin
    if not _address_allowed(host, origin in allowed_private):
        raise ValueError('IP address is not permitted')
    return origin


class SafeResolver(AbstractResolver):
    def __init__(self, allowed_private=(), resolver=None):
        self.resolver = resolver or DefaultResolver()
        self.private_hosts = {(urlsplit(origin).hostname, urlsplit(origin).port or 443) for origin in allowed_private}

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await self.resolver.resolve(host, port, family)
        private_allowed = (host.lower().rstrip('.'), port) in self.private_hosts
        if not records or any(not _address_allowed(record['host'], private_allowed) for record in records):
            raise OSError('Zabbix address is not permitted')
        return records

    async def close(self):
        await self.resolver.close()


def no_redirect_trace():
    trace = aiohttp.TraceConfig()
    async def reject_redirect(session, context, params):
        raise aiohttp.ClientError('Redirect is not permitted')
    trace.on_request_redirect.append(reject_redirect)
    return trace
