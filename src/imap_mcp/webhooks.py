"""Standard Webhooks signing and direct, validated HTTPS connections."""

import base64
import hmac
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
from urllib.parse import urlsplit


def callback_target(url):
    allowed = os.environ.get('IMAP_EVENT_CALLBACK_HOSTS',
                             'connectors.api.openai.com,connectors.api.openai.org')
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or any(ord(c) <= 32 or ord(c) >= 127 for c in url):
        raise ValueError('Invalid callback URL')
    target = urlsplit(url)
    if (target.scheme != 'https' or target.hostname not in {host.strip().lower() for host in allowed.split(',')}
            or not target.hostname or target.port not in (443, None) or target.username is not None
            or target.password is not None or target.fragment or not target.path or '\\' in url):
        raise ValueError('Callback host is not permitted')
    return target


def signing_key(secret):
    if not isinstance(secret, str) or not secret.startswith('whsec_') or len(secret) > 100:
        raise ValueError('Invalid signing secret')
    key = base64.b64decode(secret[6:], validate=True)
    if not 24 <= len(key) <= 64:
        raise ValueError('Invalid signing key length')
    return key


def signed_request(subscription_id, event_id, payload, keys, now=None):
    body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    timestamp = str(int(time.time() if now is None else now))
    signed = f'{event_id}.{timestamp}.'.encode() + body
    signatures = ' '.join('v1,' + base64.b64encode(hmac.digest(key, signed, 'sha256')).decode() for key in keys)
    return body, {'Content-Type': 'application/json', 'webhook-id': event_id, 'webhook-timestamp': timestamp,
                  'webhook-signature': signatures, 'X-MCP-Subscription-Id': subscription_id}


def public_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and (
        isinstance(ip, ipaddress.IPv4Address) or ip in ipaddress.ip_network('2000::/3'))


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, addresses):
        super().__init__(host, 443, timeout=5, context=ssl.create_default_context())
        self.addresses = addresses

    def connect(self):
        for family, kind, protocol, _, address in self.addresses:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(self.timeout)
            try:
                sock.connect(address)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError:
                sock.close()
        raise OSError('Callback TLS connection failed')


def post_callback(url, body, headers, verification=False):
    target = callback_target(url)
    addresses = socket.getaddrinfo(target.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or len(addresses) > 16 or not all(public_address(item[4][0]) for item in addresses):
        raise ValueError('Invalid HTTPS destination')
    path = target.path + (f'?{target.query}' if target.query else '')
    conn = PinnedHTTPS(target.hostname, addresses)
    try:
        conn.request('POST', path, body=body, headers=headers)
        with conn.getresponse() as response:
            # http.client never follows redirects. Only challenge responses need a body.
            raw = response.read(4097) if verification and 200 <= response.status < 300 else b''
            return response.status, raw
    finally:
        conn.close()
