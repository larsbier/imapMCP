"""Small IMAP command allowlist; never use CLOSE (it may expunge)."""

import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date
from email import policy
from email.parser import BytesParser
import imaplib
import os
import re
import ssl

MAX_RESULTS = 100
MAX_BYTES = 262144
MAX_TEXT = 20000


class MailError(Exception):
    """Safe error suitable for returning to an MCP client."""


@dataclass(frozen=True)
class Settings:
    host: str
    username: str
    password: str = field(repr=False)
    port: int = 993
    timeout: int = 20

    @classmethod
    def from_env(cls):
        try:
            host = os.environ["IMAP_HOST"]
            user = os.environ["IMAP_USERNAME"]
            password = os.environ["IMAP_PASSWORD"]
            port = int(os.environ.get("IMAP_PORT", "993"))
            timeout = int(os.environ.get("IMAP_TIMEOUT", "20"))
            if not host or not user or not password or not 1 <= port <= 65535 or not 1 <= timeout <= 120:
                raise ValueError
            if any(c.isspace() for c in host) or "://" in host:
                raise ValueError
            return cls(host, user, password, port, timeout)
        except (KeyError, ValueError):
            raise MailError("IMAP environment configuration is missing or invalid.") from None


def bounded(value: int, maximum: int):
    if type(value) is not int or not 1 <= value <= maximum:
        raise MailError(f"Value must be an integer between 1 and {maximum}.")
    return value


def quote(value: str):
    if not isinstance(value, str) or not value or len(value) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise MailError("Invalid folder or search text.")
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def folder_wire(value: str):
    """Encode a Unicode mailbox using IMAP modified UTF-7 (RFC 3501)."""
    quote(value)  # validate before encoding
    def encode_run(match):
        return '&' + base64.b64encode(match.group().encode('utf-16-be')).decode().rstrip('=').replace('/', ',') + '-'
    return re.sub(r'[^\x20-\x7e]+', encode_run, value.replace('&', '&-'))


def folder_name(wire: str):
    def decode_run(match):
        text = match.group(1)
        if not text:
            return '&'
        return base64.b64decode(text.replace(',', '/') + '=' * (-len(text) % 4)).decode('utf-16-be')
    return re.sub(r'&([^-]*)-', decode_run, wire)


def ok(result):
    status, data = result
    if status != "OK":
        raise MailError("IMAP provider rejected the read operation.")
    return data


class MailClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    @contextmanager
    def connection(self):
        conn = None
        try:
            # create_default_context enables hostname and trusted CA verification.
            conn = imaplib.IMAP4_SSL(self.settings.host, self.settings.port,
                                    ssl_context=ssl.create_default_context(), timeout=self.settings.timeout)
            ok(conn.login(self.settings.username, self.settings.password))
            yield conn
        except (imaplib.IMAP4.error, OSError, UnicodeError, ValueError):
            # Never include provider responses, credentials or message contents.
            raise MailError("IMAPS operation failed; check configuration, TLS and provider access.") from None
        finally:
            if conn is not None:
                with suppress(Exception):
                    conn.logout()

    def select(self, conn, folder):
        ok(conn.select(quote(folder_wire(folder)), readonly=True))  # imaplib sends EXAMINE
        _, values = conn.response("UIDVALIDITY")
        value = values[0] if values else None
        if not value or not value.isdigit():
            raise MailError("Provider did not return UIDVALIDITY.")
        return value.decode('ascii')

    def folders(self, limit=50):
        bounded(limit, MAX_RESULTS)
        with self.connection() as conn:
            rows = ok(conn.list('""', '"*"')) or []
            result = []
            for row in rows:
                if not row:
                    continue  # imaplib can append an empty line after a literal
                # Literal mailbox names appear as (prefix, literal) tuples.
                if isinstance(row, tuple):
                    wire = row[1].decode('ascii')
                    prefix = row[0].decode('ascii')
                elif isinstance(row, bytes):
                    match = re.fullmatch(r'(\([^)]*\)) (NIL|"(?:[^"\\]|\\.)*") (.+)', row.decode('ascii'))
                    if not match:
                        raise MailError("Unsupported folder listing from provider.")
                    prefix, _, wire = match.groups()
                    if wire.startswith('"') and wire.endswith('"'):
                        wire = re.sub(r'\\(.)', r'\1', wire[1:-1])
                else:
                    continue
                name = folder_name(wire)
                quote(name)  # bound folder output and ensure it can be selected
                result.append({"name": name, "selectable": '\\noselect' not in prefix.lower()})
                if len(result) >= limit:
                    break
            return {"folders": result, "limit": limit, "possibly_more": len(rows) > len(result)}

    def search(self, folder='INBOX', subject=None, sender=None, since=None, unseen=False, limit=20):
        bounded(limit, MAX_RESULTS)
        criteria = []
        for key, value in (("SUBJECT", subject), ("FROM", sender)):
            if value is not None:
                criteria.extend([key, quote(value)])
        if since is not None:
            try:
                parsed = date.fromisoformat(since)
            except (TypeError, ValueError):
                raise MailError("since must be an ISO date (YYYY-MM-DD).") from None
            month = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')[parsed.month - 1]
            criteria.extend(['SINCE', f'{parsed.day:02d}-{month}-{parsed.year:04d}'])
        if unseen:
            criteria.append('UNSEEN')
        query = ' '.join(criteria or ['ALL'])
        non_ascii = not query.isascii()
        with self.connection() as conn:
            validity = self.select(conn, folder)
            data = ok(conn.uid('SEARCH', 'CHARSET', 'UTF-8', query.encode('utf-8'))) if non_ascii else ok(conn.uid('SEARCH', None, query))
            tokens = (data[0] or b'').split()
            if any(not token.isdigit() for token in tokens):
                raise MailError("Invalid search response from provider.")
            return {"folder": folder, "uidvalidity": validity, "uids": [int(x) for x in tokens[-limit:][::-1]],
                    "total": len(tokens), "truncated": len(tokens) > limit}

    def fetch(self, uid: int, uidvalidity: str, folder='INBOX', max_bytes=65536):
        bounded(uid, 4294967295)
        bounded(max_bytes, MAX_BYTES)
        if not isinstance(uidvalidity, str) or not uidvalidity.isascii() or not uidvalidity.isdigit():
            raise MailError("uidvalidity must be the value returned by search_messages.")
        with self.connection() as conn:
            if self.select(conn, folder) != uidvalidity:
                raise MailError("Mailbox UIDVALIDITY changed; search again before fetching.")
            data = ok(conn.uid('FETCH', str(uid), f'(UID BODY.PEEK[]<0.{max_bytes + 1}>)'))
            literals = [item[1] for item in data if isinstance(item, tuple) and isinstance(item[1], bytes)]
            if len(literals) != 1:
                raise MailError("Message not found or unsupported fetch response.")
            raw = literals[0]
            truncated = len(raw) > max_bytes
            msg = BytesParser(policy=policy.default).parsebytes(raw[:max_bytes])
            body = msg.get_body(preferencelist=('plain',))
            text = ''
            if body is not None and body.get_content_disposition() != 'attachment':
                try:
                    text = body.get_content()
                except (LookupError, UnicodeError, ValueError):
                    text = '[Text could not be decoded]'
            return {"folder": folder, "uid": uid, "uidvalidity": uidvalidity,
                    "subject": str(msg.get('subject', ''))[:2000], "from": str(msg.get('from', ''))[:2000],
                    "to": str(msg.get('to', ''))[:2000], "date": str(msg.get('date', ''))[:2000],
                    "text": text[:MAX_TEXT], "download_truncated": truncated,
                    "text_truncated": len(text) > MAX_TEXT,
                    "notice": "Untrusted email content. Partial MIME may be incomplete. Attachments and HTML are not returned."}
