"""Authenticated local webhook that asks a Zabbix worker to poll sooner."""

import hashlib
import hmac

from aiohttp import web


def token(secret, location_id):
    return hmac.new(secret.encode('utf-8'), str(location_id).encode('ascii'), hashlib.sha256).hexdigest()


def application(secret, wakes):
    if len(secret.encode('utf-8')) < 32:
        raise ValueError('Zabbix webhook secret must contain at least 32 bytes')
    app = web.Application(client_max_size=1024)

    async def wake(request):
        location = request.match_info['location']
        supplied = request.headers.get('X-Svitlo-Secret', '')
        if not location.isascii() or not location.isdigit() or len(location) > 18:
            raise web.HTTPNotFound()
        expected = token(secret, int(location))
        if not hmac.compare_digest(supplied.encode('utf-8'), expected.encode('ascii')):
            raise web.HTTPUnauthorized()
        event = wakes.get(int(location))
        if event:
            event.set()
        return web.Response(status=204)

    app.router.add_post('/zabbix/{location}', wake)
    return app
