"""Loopback-only Streamable HTTP plus MCP Events for the authenticated tunnel."""

import hmac
import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from threading import Event, Thread

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .client import MailClient, MailError, Settings
from .events import EventError, MailEvents
from .server import mcp

LOCAL_PORT = 8787
LOCAL_HEADER = 'x-imap-mcp-tunnel'
EVENT_METHODS = frozenset({'events/list', 'events/subscribe', 'events/unsubscribe'})
MAX_REQUEST = 65536


class EventEndpoint:
    def __init__(self, app, events, token):
        self.app = app
        self.events = events
        self.token = token.encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        credentials = headers.getlist(LOCAL_HEADER)
        if len(credentials) != 1 or not hmac.compare_digest(credentials[0].encode('latin-1'), self.token):
            return await Response(status_code=401)(scope, receive, send)
        if scope['path'] != '/mcp':
            return await Response(status_code=404)(scope, receive, send)
        if scope['method'] != 'POST':
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_REQUEST:
                return await Response(status_code=413)(scope, receive, send)
            body.extend(part)
        try:
            packet = json.loads(body)
        except (ValueError, RecursionError):
            packet = None
        if isinstance(packet, dict) and isinstance(packet.get('method'), str) and packet['method'] in EVENT_METHODS:
            response = await self.handle_event(packet)
            return await response(scope, receive, send)

        consumed = False

        async def replay():
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {'type': 'http.request', 'body': bytes(body), 'more_body': False}

        return await self.app(scope, replay, send)

    async def handle_event(self, packet):
        request_id = packet.get('id')
        if type(request_id) not in (str, int) or packet.get('jsonrpc') != '2.0':
            return JSONResponse({'jsonrpc': '2.0', 'id': None,
                                 'error': {'code': -32600, 'message': 'Invalid Request'}}, status_code=400)
        result = {'jsonrpc': '2.0', 'id': request_id}
        try:
            result['result'] = await run_in_threadpool(self.events.request, packet['method'], packet.get('params', {}))
        except EventError as exc:
            result['error'] = exc.error
        except (sqlite3.Error, MailError):
            result['error'] = {'code': -32000, 'message': 'Mail event request failed. Try again later.'}
        return JSONResponse(result)


def create_app():
    token = os.environ.get('IMAP_LOCAL_TUNNEL_TOKEN', '')
    if len(token) < 32 or not token.isascii():
        raise RuntimeError('Missing private tunnel credential')
    os.umask(0o077)
    events = MailEvents(MailClient(Settings.from_env()), os.environ.get('IMAP_EVENT_STATE_DIR', '/var/lib/imap-mcp'))
    # SDK v1 preserves unknown capabilities but has no request types for this draft.
    # The HTTP adapter handles just those methods and delegates the rest to FastMCP.
    server = mcp._mcp_server
    capabilities = server.get_capabilities

    def event_capabilities(*args, **kwargs):
        return capabilities(*args, **kwargs).model_copy(update={'events': {}})

    server.get_capabilities = event_capabilities
    app = mcp.streamable_http_app()
    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        stop = Event()
        worker = Thread(target=events.run, args=(stop,), daemon=True, name='imap-event-watcher')
        async with sdk_lifespan(app):
            worker.start()
            try:
                yield
            finally:
                stop.set()
                events.wake.set()
                await run_in_threadpool(worker.join, 2)

    app.router.lifespan_context = lifespan
    return EventEndpoint(app, events, token)


def main():
    import uvicorn

    logging.basicConfig(level=logging.WARNING)
    uvicorn.run(create_app(), host='127.0.0.1', port=LOCAL_PORT, log_level='warning',
                access_log=False, proxy_headers=False)


if __name__ == '__main__':
    main()
