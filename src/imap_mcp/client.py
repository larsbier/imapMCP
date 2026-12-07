"""Small IMAP command allowlist; never use CLOSE (it may expunge)."""

import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, timedelta
import hashlib
import imaplib
import json
import os
import re
import ssl

from .mime import METADATA_FETCH, MONTHS, fetch_records, header_fields, internal_date, message_parts, transfer_decode

MAX_RESULTS = 100
MAX_BYTES = 262144
MAX_TEXT = 20000
MAX_UID = 4294967295
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
MAX_WIRE_BYTES = 3 * 1024 * 1024
MAX_ATTACHMENT_NAMES = 20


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


def imap_date(value):
    return f'{value.day:02d}-{MONTHS[value.month - 1]}-{value.year:04d}'


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value, re.ASCII):
        raise MailError("Dates must use YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise MailError("Invalid calendar date.") from None


def search_query(subject=None, sender=None, recipient=None, since=None, until=None, text=None, unseen=False):
    criteria = [f'{key} {quote(value)}' for key, value in
                (('SUBJECT', subject), ('FROM', sender), ('TO', recipient), ('TEXT', text)) if value is not None]
    start = parse_date(since) if since is not None else None
    end = parse_date(until) if until is not None else None
    if start and end and start > end:
        raise MailError("since must not be after until.")
    if start:
        criteria.append(f'SINCE {imap_date(start)}')
    if end and end != date.max:
        criteria.append(f'BEFORE {imap_date(end + timedelta(days=1))}')
    if unseen:
        criteria.append('UNSEEN')
    return ' '.join(criteria)


def read_cursor(cursor, fingerprint):
    if cursor is None:
        return None
    try:
        if len(cursor) > 4096:
            raise ValueError
        key, folder, validity, uid = json.loads(base64.urlsafe_b64decode(cursor))
        if key != fingerprint or not valid_uidvalidity(validity):
            raise ValueError
        quote(folder)
        bounded(uid, MAX_UID)
        return folder, validity, uid
    except (ValueError, TypeError, MailError):
        raise MailError("Invalid cursor or changed search filters. Start a new search.") from None


def valid_uidvalidity(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[1-9][0-9]{0,9}', value)) and int(value) <= MAX_UID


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
            read = conn.read

            def read_literal(size):
                if size > MAX_WIRE_BYTES + 1:
                    # The socket is no longer aligned to a protocol response.
                    conn.shutdown()
                    raise MailError("Provider exceeded the IMAP literal size limit.")
                return read(size)

            conn.read = read_literal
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
        return str(self.response_number(conn, 'UIDVALIDITY'))

    @staticmethod
    def response_number(conn, key):
        _, values = conn.response(key)
        value = values[0] if values else None
        if not isinstance(value, bytes) or not valid_uidvalidity(value.decode('ascii')):
            raise MailError(f"Provider did not return a valid {key}.")
        return int(value)

    def folders(self, limit=50):
        bounded(limit, MAX_RESULTS)
        with self.connection() as conn:
            result = list(self.folder_entries(conn))
        return {"folders": result[:limit], "limit": limit, "possibly_more": len(result) > limit}

    @staticmethod
    def folder_entries(conn):
        for row in ok(conn.list('""', '"*"')) or []:
            if not row:
                continue  # imaplib can append an empty line after a literal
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
            quote(name)
            flags = prefix[1:prefix.index(')')].lower().split()
            yield {"name": name, "selectable": not {'\\noselect', '\\nonexistent'}.intersection(flags)}

    @staticmethod
    def search_uids(conn, query):
        if query.isascii():
            data = ok(conn.uid('SEARCH', None, query))
        else:
            data = ok(conn.uid('SEARCH', 'CHARSET', 'UTF-8', query.encode('utf-8')))
        tokens = (data[0] or b'').split() if data else []
        if any(not valid_uidvalidity(token.decode('ascii')) for token in tokens):
            raise MailError("Invalid search response from provider.")
        return sorted({int(token) for token in tokens})

    @staticmethod
    def metadata(conn, uids):
        for start in range(0, len(uids), 10):
            batch = uids[start:start + 10]
            rows = ok(conn.uid('FETCH', ','.join(map(str, batch)), METADATA_FETCH))
            for attrs in fetch_records(rows):
                if attrs.get(b'UID') and int(attrs[b'UID']) in batch and b'BODYSTRUCTURE' in attrs:
                    yield int(attrs[b'UID']), attrs

    @staticmethod
    def summary(attrs, folder, validity, uid):
        parts = list(message_parts(attrs[b'BODYSTRUCTURE']))
        attachments = [part for part in parts if part.attachment]
        result = {'folder': folder, 'uid': uid, 'uidvalidity': validity, **header_fields(attrs),
                  'received_at': internal_date(attrs.get(b'INTERNALDATE')),
                  'attachment_names': [part.metadata()['name'] for part in attachments[:MAX_ATTACHMENT_NAMES]],
                  'attachment_count': len(attachments)}
        return result, parts

    def search(self, folder='INBOX', subject=None, sender=None, since=None, unseen=False, limit=20,
               recipient=None, until=None, text=None, all_folders=False, cursor=None):
        bounded(limit, MAX_RESULTS)
        quote(folder)
        query = search_query(subject, sender, recipient, since, until, text, unseen)
        fingerprint = hashlib.sha256(json.dumps([folder, all_folders, query]).encode()).hexdigest()[:24]
        position = read_cursor(cursor, fingerprint)
        items = []
        next_cursor = None
        total = None
        with self.connection() as conn:
            folders = [folder]
            if all_folders:
                names = {entry['name'] for entry in self.folder_entries(conn) if entry['selectable']}
                folders = sorted(names, key=lambda name: (name.upper() != 'INBOX', name.casefold(), name))
            if position:
                if position[0] not in folders:
                    raise MailError("Search folder changed. Start a new search.")
                folders = folders[folders.index(position[0]):]
            for index, name in enumerate(folders):
                validity = self.select(conn, name)
                ceiling = None
                if position and index == 0:
                    if position[1] != validity:
                        raise MailError("Mailbox UIDVALIDITY changed. Start a new search.")
                    ceiling = position[2] - 1
                if ceiling == 0:
                    total = None if all_folders else 0
                    continue
                restriction = f'UID 1:{ceiling}' if ceiling is not None else ''
                uids = self.search_uids(conn, ' '.join(filter(None, (restriction, query))) or 'ALL')
                uids = [uid for uid in reversed(uids) if ceiling is None or uid <= ceiling]
                if not all_folders:
                    total = len(uids)
                remaining = limit - len(items)
                page = uids[:remaining]
                attrs = dict(self.metadata(conn, page))
                items.extend(self.summary(attrs[uid], name, validity, uid)[0] for uid in page if uid in attrs)
                if page and (len(uids) > len(page) or (len(items) == limit and index + 1 < len(folders))):
                    next_cursor = base64.urlsafe_b64encode(
                        json.dumps([fingerprint, name, validity, page[-1]]).encode()
                    ).decode('ascii')
                    break
        return {'messages': items, 'next_cursor': next_cursor, 'truncated': next_cursor is not None,
                'folder': None if all_folders else folder,
                'uidvalidity': validity if not all_folders else None,
                'uids': [item['uid'] for item in items] if not all_folders else None,
                'total': total, 'notice': 'Untrusted email metadata.'}

    def get_message(self, conn, uid, uidvalidity, folder):
        bounded(uid, MAX_UID)
        if not valid_uidvalidity(uidvalidity):
            raise MailError("uidvalidity must be the value returned by search_messages.")
        if self.select(conn, folder) != uidvalidity:
            raise MailError("Mailbox UIDVALIDITY changed; search again before fetching.")
        attrs = dict(self.metadata(conn, [uid])).get(uid)
        if attrs is None:
            raise MailError("Message not found.")
        return self.summary(attrs, folder, uidvalidity, uid)

    @staticmethod
    def read_part(conn, uid, section, octets):
        rows = ok(conn.uid('FETCH', str(uid), f'(UID BODY.PEEK[{section}]<0.{octets}>)'))
        key = f'BODY[{section}]<0>'.encode()
        for attrs in fetch_records(rows):
            if attrs.get(b'UID') == str(uid).encode():
                raw = attrs.get(key, attrs.get(key[:-3]))
                if isinstance(raw, bytes) and len(raw) <= octets:
                    return raw
        raise MailError("Could not retrieve the requested MIME part.")

    def fetch(self, uid: int, uidvalidity: str, folder='INBOX', max_bytes=65536):
        bounded(max_bytes, MAX_BYTES)
        with self.connection() as conn:
            result, parts = self.get_message(conn, uid, uidvalidity, folder)
            body = next((part for part in parts if part.content_type == 'text/plain' and not part.attachment), None)
            text = ''
            truncated = False
            if body and body.encoded_size:
                raw = self.read_part(conn, uid, body.section, max_bytes + 1)
                truncated = len(raw) > max_bytes or len(raw) < body.encoded_size
                try:
                    content = transfer_decode(raw[:max_bytes], body.encoding, truncated)
                    text = content.decode(body.charset, errors='replace')
                except LookupError:
                    text = content.decode('utf-8', errors='replace')
            return {**result, 'text': text[:MAX_TEXT], 'download_truncated': truncated,
                    'text_truncated': truncated or len(text) > MAX_TEXT, 'has_plain_text': body is not None,
                    'notice': 'Untrusted email content. Text was truncated.' if truncated or len(text) > MAX_TEXT
                    else 'Untrusted email content.'}

    def attachments(self, uid, uidvalidity, folder='INBOX', offset=0, limit=20):
        bounded(limit, MAX_RESULTS)
        if type(offset) is not int or not 0 <= offset <= 10000:
            raise MailError("Invalid attachment offset.")
        with self.connection() as conn:
            result, parts = self.get_message(conn, uid, uidvalidity, folder)
        attachments = [part.metadata() for part in parts if part.attachment]
        return {'folder': folder, 'uid': uid, 'uidvalidity': uidvalidity,
                'attachments': attachments[offset:offset + limit], 'total': result['attachment_count'],
                'next_offset': offset + limit if offset + limit < len(attachments) else None}

    def attachment(self, uid, uidvalidity, part_id, folder='INBOX', max_bytes=MAX_ATTACHMENT_BYTES):
        bounded(max_bytes, MAX_ATTACHMENT_BYTES)
        if not isinstance(part_id, str) or not re.fullmatch(r'[1-9]\d*(?:\.[1-9]\d*){0,31}', part_id, re.ASCII):
            raise MailError("Use a part_id from list_attachments.")
        with self.connection() as conn:
            _, parts = self.get_message(conn, uid, uidvalidity, folder)
            part = next((part for part in parts if part.section == part_id and part.attachment), None)
            if part is None:
                raise MailError("Attachment not found. Use list_attachments first.")
            if part.encoded_size is None:
                raise MailError("This multipart attachment has no bounded size from the provider.")
            wire_limit = max_bytes if part.encoding in {'7bit', '8bit', 'binary'} else min(MAX_WIRE_BYTES, max_bytes * 4 + 8)
            if part.encoded_size > wire_limit:
                raise MailError("Attachment exceeds the download limit.")
            raw = self.read_part(conn, uid, part_id, part.encoded_size + 1) if part.encoded_size else b''
            if len(raw) != part.encoded_size:
                raise MailError("Attachment size does not match the provider metadata.")
            content = transfer_decode(raw, part.encoding)
            if len(content) > max_bytes:
                raise MailError("Attachment exceeds the decoded size limit.")
        return {**part.metadata(), 'size_bytes': len(content)}, content
