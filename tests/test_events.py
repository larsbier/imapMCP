import base64
import hmac
import json
import asyncio
from threading import Event
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from imap_mcp.client import MailClient, Settings
from imap_mcp.events import EVENT_NAME, EventError, MailEvents
from imap_mcp.http_server import create_app
from imap_mcp.webhooks import public_address

KEY = b'k' * 32
CALLBACK = 'https://connectors.api.openai.com/webhook/mcp-events/test'


@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = Settings('example.net', 'test-user', 'test-pass')
    client = MailClient(settings)
    conn = MagicMock()
    conn.select.return_value = ('OK', [])
    conn.login.return_value = ('OK', [])
    conn.response.side_effect = lambda name: (name, [b'42' if name == 'UIDVALIDITY' else b'100'])
    monkeypatch.setattr('imap_mcp.client.imaplib.IMAP4_SSL', lambda *args, **kwargs: conn)
    deliveries = []
    statuses = []

    def callback(url, body, headers, verification=False):
        assert url == CALLBACK
        prefix = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode()
        expected = 'v1,' + base64.b64encode(hmac.digest(KEY, prefix + body, 'sha256')).decode()
        assert hmac.compare_digest(expected, headers['webhook-signature'])
        payload = json.loads(body)
        if verification:
            return 200, json.dumps({'challenge': payload['challenge']}).encode()
        deliveries.append((payload, headers))
        return (statuses.pop(0) if statuses else 200), b''

    monkeypatch.setattr('imap_mcp.events.post_callback', callback)
    return MailEvents(client, tmp_path), conn, deliveries, statuses


def params(sender=None):
    return {'name': EVENT_NAME, 'arguments': {'sender': sender} if sender else {},
            'delivery': {'mode': 'webhook', 'url': CALLBACK,
                         'secret': 'whsec_' + base64.b64encode(KEY).decode()}}


def test_events_are_opt_in_and_deduplicate_after_worker_restart(service):
    events, conn, deliveries, _ = service
    assert not events.collect(conn, '42', 99)
    conn.uid.assert_not_called()
    args = params('billing@example.net')
    subscription = events.request('events/subscribe', args)
    assert events.request('events/subscribe', args)['id'] == subscription['id']
    conn.select.assert_called_once_with('"INBOX"', readonly=True)
    conn.uid.side_effect = [
        ('OK', [b'100']),
        ('OK', [b'7 (UID 100 FLAGS (\\Seen) INTERNALDATE " 1-Dec-2026 10:30:12 +0200")']),
    ]
    events.collect(conn, '42', 101)
    assert conn.uid.call_args_list[0].args == ('SEARCH', None, 'UID 100:101 FROM "billing@example.net"')
    assert conn.uid.call_args_list[1].args == ('FETCH', '100', '(UID INTERNALDATE)')
    recovered = MailEvents(events.client, events.path.parent)
    recovered.deliver()
    recovered.collect(conn, '42', 101)
    recovered.deliver()
    assert len(deliveries) == 1
    payload, headers = deliveries[0]
    assert payload['name'] == EVENT_NAME and payload['eventId'] == headers['webhook-id']
    assert payload['data'] == {'uid': 100, 'folder': 'INBOX', 'uidvalidity': '42'}
    assert payload['timestamp'] == '2026-12-01T08:30:12+00:00'
    recovered.request('events/unsubscribe', args)
    recovered.request('events/unsubscribe', args)
    recovered.collect(conn, '42', 102)
    assert conn.uid.call_count == 2


def test_http_retry_keeps_webhook_id_and_uidvalidity_resets_baseline(service):
    events, conn, deliveries, statuses = service
    events.request('events/subscribe', params())
    conn.uid.side_effect = [
        ('OK', [b'100']), ('OK', [b'7 (UID 100 INTERNALDATE " 1-Dec-2026 10:30:12 +0200")']),
    ]
    events.collect(conn, '42', 100)
    statuses.extend([503, 200])
    events.deliver()
    with events.database() as db:
        db.execute('UPDATE queue SET retry_at=0')
    events.deliver()
    assert len(deliveries) == 2
    assert deliveries[0][0] == deliveries[1][0]
    events.collect(conn, '43', 10)
    with events.database() as db:
        assert tuple(db.execute('SELECT validity,last_uid FROM subscriptions').fetchone()) == ('43', 10)


def test_idle_is_only_a_wake_signal_and_rechecks_inbox(service):
    events, conn, _, _ = service
    events.request('events/subscribe', params())
    stop = Event()
    conn.capabilities = ('IMAP4REV1', 'IDLE')
    conn.idle.return_value.__enter__.return_value = iter([('EXISTS', [b'100'])])
    original = events.collect
    observed = []

    def collect(connection, validity, upper):
        observed.append((validity, upper))
        if len(observed) == 2:
            stop.set()
        return original(connection, validity, upper)

    events.collect = collect
    events.watch(stop)
    assert observed == [('42', 99), ('42', 99)]
    conn.idle.assert_called_once()


def test_invalid_callback_and_challenge_never_activate(service, monkeypatch):
    events, _, _, _ = service
    invalid = params()
    invalid['delivery']['url'] = 'https://127.0.0.1/mcp'
    with pytest.raises(EventError) as err:
        events.request('events/subscribe', invalid)
    assert err.value.error['code'] == -32602
    monkeypatch.setattr('imap_mcp.events.post_callback', lambda *a, **k: (200, b'{"challenge":"wrong"}'))
    with pytest.raises(EventError) as err:
        events.request('events/subscribe', params())
    assert err.value.error['code'] == -32015
    with events.database() as db:
        assert db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0] == 0
    for address in ('127.0.0.1', '10.0.0.1', '::ffff:169.254.169.254', 'ff02::1', '100.64.0.1'):
        assert not public_address(address)


def test_authenticated_http_discovery_exposes_tools_and_events(tmp_path, monkeypatch):
    token = 'a' * 32
    for key, value in {'IMAP_HOST': 'example.net', 'IMAP_USERNAME': 'test', 'IMAP_PASSWORD': 'dummy',
                       'IMAP_EVENT_STATE_DIR': str(tmp_path), 'IMAP_LOCAL_TUNNEL_TOKEN': token}.items():
        monkeypatch.setenv(key, value)
    headers = {'accept': 'application/json, text/event-stream', 'x-imap-mcp-tunnel': token}
    async def verify():
        app = create_app()
        async with app.app.router.lifespan_context(app.app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1:8787') as client:
                async def rpc(method, params=None, auth=headers):
                    return await client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': method,
                                                           'params': params or {}}, headers=auth)

                assert (await rpc('events/list', auth={})).status_code == 401
                assert (await rpc('tools/list', auth={})).status_code == 401
                init = await rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                                'clientInfo': {'name': 'test', 'version': '1'}})
                assert init.json()['result']['capabilities']['events'] == {}
                catalog = await rpc('events/list')
                assert catalog.json()['result']['events'][0]['name'] == EVENT_NAME
                tools = await rpc('tools/list')
                assert 'fetch_attachment' in {tool['name'] for tool in tools.json()['result']['tools']}
    asyncio.run(verify())
