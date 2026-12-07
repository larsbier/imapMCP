"""Opt-in INBOX subscriptions with a durable UID checkpoint and delivery queue."""

import hashlib
import hmac
import http.client
import json
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

from .client import MailError, ok, quote
from .mime import fetch_records, internal_date
from .webhooks import callback_target, post_callback, signed_request, signing_key

EVENT_NAME = 'email.received'
FOLDER = 'INBOX'
CHECK_INTERVAL = 30
MAX_SUBSCRIPTIONS = 32
UID_WINDOW = 100
MAX_PENDING = 1000
MAX_TTL = 7 * 86400
DATA_KEYS = {'folder': {'type': 'string', 'const': FOLDER}, 'uid': {'type': 'integer'},
             'uidvalidity': {'type': 'string'}}
CATALOG = {'events': [{
    'name': EVENT_NAME,
    'description': 'A new message arrived in INBOX, regardless of its read status. Only a message reference is sent.',
    'delivery': ['webhook'],
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
        'folder': {'type': 'string', 'const': FOLDER, 'default': FOLDER},
        'sender': {'type': 'string', 'description': 'Optional IMAP FROM substring, e.g. an email address.'},
    }},
    'payloadSchema': {'type': 'object', 'additionalProperties': False, 'required': list(DATA_KEYS),
                      'properties': DATA_KEYS},
}]}


class EventError(Exception):
    def __init__(self, code, message, reason=None):
        super().__init__(message)
        self.error = {'code': code, 'message': message}
        if reason:
            self.error['data'] = {'reason': reason}


def iso_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def stable_id(prefix, *values):
    encoded = json.dumps(values, separators=(',', ':'), ensure_ascii=True).encode()
    return prefix + hashlib.sha256(encoded).hexdigest()


class MailEvents:
    def __init__(self, client, directory):
        self.client = client
        account = stable_id('', client.settings.host, client.settings.port, client.settings.username)
        self.path = Path(directory) / f'{account}.sqlite3'
        self.wake = Event()
        with self.database() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL, sender TEXT, secret BLOB NOT NULL,
                    previous_secret BLOB, rotate_until REAL NOT NULL DEFAULT 0,
                    expires REAL NOT NULL, validity TEXT NOT NULL, last_uid INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS queue (
                    subscription TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                    id TEXT NOT NULL, validity TEXT NOT NULL, uid INTEGER NOT NULL, received TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (subscription, id)
                );
                CREATE TABLE IF NOT EXISTS verified (
                    url TEXT PRIMARY KEY, key_digest TEXT NOT NULL, expires REAL NOT NULL
                );
            """)

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            yield db

    def verify(self, sid, url, key, now):
        digest = hashlib.sha256(key).hexdigest()
        with self.database() as db:
            cached = db.execute('SELECT 1 FROM verified WHERE url=? AND key_digest=? AND expires>?',
                                (url, digest, now)).fetchone()
        if cached:
            return
        challenge = uuid4().hex
        body, headers = signed_request(sid, 'msg_verification_' + uuid4().hex,
                                       {'type': 'verification', 'challenge': challenge}, [key])
        try:
            status, response = post_callback(url, body, headers, verification=True)
            echoed = json.loads(response).get('challenge') if 200 <= status < 300 and len(response) <= 4096 else None
            if not isinstance(echoed, str) or not hmac.compare_digest(echoed.encode(), challenge.encode()):
                raise ValueError
        except TimeoutError:
            raise EventError(-32015, 'Callback verification timed out.', 'timeout') from None
        except (ValueError, OSError, TypeError, AttributeError, http.client.HTTPException):
            raise EventError(-32015, 'Callback verification failed.', 'challenge_failed') from None
        with self.database() as db:
            db.execute('DELETE FROM verified WHERE expires<=?', (now,))
            db.execute('INSERT OR REPLACE INTO verified VALUES (?, ?, ?)', (url, digest, now + 300))
            db.execute('DELETE FROM verified WHERE url NOT IN (SELECT url FROM verified ORDER BY expires DESC LIMIT 64)')

    def request(self, method, params):
        if method == 'events/list':
            return CATALOG
        try:
            if not isinstance(params, dict) or params.get('name') != EVENT_NAME:
                raise ValueError
            arguments = params.get('arguments', {})
            delivery = params.get('delivery')
            if (not isinstance(arguments, dict) or arguments.keys() - {'folder', 'sender'}
                    or arguments.get('folder', FOLDER) != FOLDER or not isinstance(delivery, dict)
                    or delivery.get('mode') != 'webhook'):
                raise ValueError
            sender, url = arguments.get('sender'), delivery.get('url')
            if sender is not None:
                quote(sender)
            callback_target(url)
            sid = stable_id('sub_', self.path.stem, url, EVENT_NAME, FOLDER, sender)
            if method == 'events/unsubscribe':
                with self.database() as db:
                    db.execute('DELETE FROM subscriptions WHERE id=?', (sid,))
                return {}
            if params.get('cursor') is not None:
                raise ValueError
            ttl = params.get('ttlMs')
            if ttl is not None and (type(ttl) is not int or ttl < 1000):
                raise ValueError
            key = signing_key(delivery.get('secret'))
        except (ValueError, MailError):
            raise EventError(-32602, 'Invalid INBOX event filters, lifetime, webhook URL or signing secret.') from None
        return self.subscribe(sid, sender, url, key, min(MAX_TTL, ttl / 1000) if ttl is not None else MAX_TTL)

    def subscribe(self, sid, sender, url, key, ttl):
        now = time.time()
        with self.database() as db:
            current = db.execute('SELECT * FROM subscriptions WHERE id=? AND expires>?', (sid, now)).fetchone()
        self.verify(sid, url, key, now)
        if current is None:
            try:
                with self.client.connection() as conn:
                    validity = self.client.select(conn, FOLDER)
                    last_uid = self.client.response_number(conn, 'UIDNEXT') - 1
            except MailError:
                raise EventError(-32000, 'Could not establish the INBOX baseline.') from None
        now = time.time()
        expires = now + ttl
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM subscriptions WHERE expires<=?', (now,))
            latest = db.execute('SELECT secret FROM subscriptions WHERE id=?', (sid,)).fetchone()
            if latest:
                if key != latest['secret']:
                    db.execute('UPDATE subscriptions SET expires=?, previous_secret=secret, rotate_until=?, secret=? WHERE id=?',
                               (expires, now + 300, key, sid))
                else:
                    db.execute('UPDATE subscriptions SET expires=? WHERE id=?', (expires, sid))
            else:
                if current is not None:
                    raise EventError(-32000, 'Subscription changed during refresh. Please retry.')
                if db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0] >= MAX_SUBSCRIPTIONS:
                    raise EventError(-32000, 'Subscription limit reached.')
                db.execute('INSERT INTO subscriptions (id,url,sender,secret,expires,validity,last_uid) VALUES (?,?,?,?,?,?,?)',
                           (sid, url, sender, key, expires, validity, last_uid))
        self.wake.set()
        return {'id': sid, 'refreshBefore': iso_time(expires), 'cursor': None, 'truncated': False}

    def collect(self, conn, validity, upper):
        """Check UIDs assigned since the last scan, including mails already read."""
        now = time.time()
        with self.database() as db:
            db.execute('DELETE FROM subscriptions WHERE expires<=?', (now,))
            db.execute('UPDATE subscriptions SET previous_secret=NULL WHERE rotate_until<=? AND previous_secret IS NOT NULL',
                       (now,))
            active = db.execute('SELECT * FROM subscriptions').fetchall()
        more = False
        for sub in active:
            if sub['validity'] != validity:
                # The previous generation cannot be mapped safely onto the new one.
                with self.database() as db:
                    db.execute('DELETE FROM queue WHERE subscription=?', (sub['id'],))
                    db.execute('UPDATE subscriptions SET validity=?, last_uid=? WHERE id=? AND validity=?',
                               (validity, upper, sub['id'], sub['validity']))
                logging.warning('INBOX UIDVALIDITY changed. Event baseline reset.')
                continue
            lower = sub['last_uid'] + 1
            if lower > upper:
                continue
            with self.database() as db:
                pending = db.execute('SELECT COUNT(*) FROM queue WHERE subscription=?', (sub['id'],)).fetchone()[0]
            end = min(upper, lower + UID_WINDOW - 1, lower + MAX_PENDING - pending - 1)
            if end < lower:
                continue
            query = f'UID {lower}:{end}'
            if sub['sender'] is not None:
                query += ' FROM ' + quote(sub['sender'])
            uids = [uid for uid in self.client.search_uids(conn, query) if lower <= uid <= end]
            dates = self.received_dates(conn, uids)
            with self.database() as db:
                changed = db.execute('UPDATE subscriptions SET last_uid=? WHERE id=? AND validity=? AND last_uid=? AND expires>?',
                                     (end, sub['id'], validity, sub['last_uid'], time.time())).rowcount
                if changed:
                    for uid in uids:
                        if uid in dates:
                            eid = stable_id('evt_', sub['id'], validity, uid)
                            db.execute('INSERT OR IGNORE INTO queue (subscription,id,validity,uid,received) VALUES (?,?,?,?,?)',
                                       (sub['id'], eid, validity, uid, dates[uid]))
            more = more or end < upper
        return more

    @staticmethod
    def received_dates(conn, uids):
        if not uids:
            return {}
        rows = ok(conn.uid('FETCH', ','.join(map(str, uids)), '(UID INTERNALDATE)'))
        return {int(attrs[b'UID']): internal_date(attrs[b'INTERNALDATE']) for attrs in fetch_records(rows)
                if attrs.get(b'UID') and attrs.get(b'INTERNALDATE')}

    def deliver(self):
        """Acknowledge 2xx, keeping event IDs stable across network retries."""
        with self.database() as db:
            jobs = db.execute(
                'SELECT q.subscription, q.id FROM queue q JOIN subscriptions s ON s.id=q.subscription '
                'WHERE q.retry_at<=? AND s.expires>? ORDER BY q.retry_at, q.uid LIMIT 16',
                (time.time(), time.time())).fetchall()
        for job in jobs:
            now = time.time()
            with self.database() as db:
                item = db.execute(
                    'SELECT q.*, s.url, s.secret, s.previous_secret, s.rotate_until FROM queue q '
                    'JOIN subscriptions s ON s.id=q.subscription WHERE q.subscription=? AND q.id=? AND s.expires>?',
                    (job['subscription'], job['id'], now)).fetchone()
            if not item:
                continue
            event = {'eventId': item['id'], 'name': EVENT_NAME, 'timestamp': item['received'], 'cursor': None,
                     'data': {'folder': FOLDER, 'uid': item['uid'], 'uidvalidity': item['validity']}}
            keys = [item['secret']]
            if item['previous_secret'] and item['rotate_until'] > now:
                keys.append(item['previous_secret'])
            body, headers = signed_request(item['subscription'], item['id'], event, keys)
            try:
                status, _ = post_callback(item['url'], body, headers)
            except (OSError, ValueError, http.client.HTTPException):
                status = 0
            with self.database() as db:
                if 200 <= status < 300:
                    db.execute('DELETE FROM queue WHERE subscription=? AND id=?', (item['subscription'], item['id']))
                elif status == 410:
                    db.execute('DELETE FROM subscriptions WHERE id=?', (item['subscription'],))
                else:
                    delay = min(900, 2 ** min(item['attempts'] + 3, 10))
                    db.execute('UPDATE queue SET attempts=attempts+1,retry_at=? WHERE subscription=? AND id=?',
                               (time.time() + delay, item['subscription'], item['id']))
                    logging.warning('Mail event webhook will retry (HTTP status %d).', status)
        return len(jobs) == 16

    def run(self, stop):
        while not stop.is_set():
            try:
                self.wake.clear()
                with self.database() as db:
                    active = db.execute('SELECT 1 FROM subscriptions WHERE expires>? LIMIT 1', (time.time(),)).fetchone()
                if active:
                    self.watch(stop)
                else:
                    with self.database() as db:
                        db.execute('DELETE FROM subscriptions WHERE expires<=?', (time.time(),))
                    self.wake.wait(CHECK_INTERVAL)
            except (MailError, sqlite3.Error):
                logging.warning('Mail event check interrupted. Retrying from the stored UID checkpoint.')
                # Queued callbacks may still be deliverable while IMAP is down.
                try:
                    self.deliver()
                except sqlite3.Error:
                    pass
                stop.wait(CHECK_INTERVAL)

    def watch(self, stop):
        with self.client.connection() as conn:
            while not stop.is_set():
                validity = self.client.select(conn, FOLDER)
                upper = self.client.response_number(conn, 'UIDNEXT') - 1
                more = self.collect(conn, validity, upper)
                delivering = self.deliver()
                if stop.is_set():
                    return
                if more or delivering:
                    continue
                with self.database() as db:
                    if not db.execute('SELECT 1 FROM subscriptions WHERE expires>? LIMIT 1', (time.time(),)).fetchone():
                        return
                if 'IDLE' in conn.capabilities and hasattr(conn, 'idle'):
                    # IDLE is just a wake signal. The following scan always starts
                    # from SQLite, even after an IMAP disconnect or process restart.
                    with conn.idle(duration=min(CHECK_INTERVAL, self.client.settings.timeout)) as responses:
                        for kind, _ in responses:
                            if kind in {'EXISTS', 'BYE'} or stop.is_set():
                                break
                else:
                    self.wake.wait(CHECK_INTERVAL)
                    self.wake.clear()
