"""Parse the subset of IMAP FETCH and BODYSTRUCTURE used by the mail tools."""

import base64
import quopri
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import Message
from email.parser import BytesParser

MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
METADATA_FETCH = '(UID INTERNALDATE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)]<0.8192>)'
TOKEN = re.compile(rb'\s*(BODY\[[^\]]*\](?:<\d+>)?|\{\d+\}\r\n|"(?:[^"\\]|\\.)*"|[()]|[^\s()]+)', re.I)


def fetch_records(rows):
    """Reassemble imaplib literal tuples and yield FETCH attribute mappings."""
    fragments = []
    for row in rows or []:
        if isinstance(row, tuple):
            fragments.extend((row[0], b'\r\n', row[1]))
            continue
        if not isinstance(row, bytes):
            continue
        fragments.append(row)
        wire = b''.join(fragments)
        fragments.clear()
        if not wire.strip():
            continue
        values = tokenize(wire)
        if len(values) != 2 or not isinstance(values[1], list):
            raise ValueError('Invalid FETCH response')
        attrs = values[1]
        if len(attrs) % 2:
            raise ValueError('Invalid FETCH attributes')
        yield {key.upper(): value for key, value in zip(attrs[::2], attrs[1::2])}
    if fragments:
        raise ValueError('Incomplete FETCH response')


def tokenize(wire):
    stack = [[]]
    offset = 0
    while offset < len(wire):
        match = TOKEN.match(wire, offset)
        if not match:
            if not wire[offset:].strip():
                break
            raise ValueError('Invalid IMAP token')
        token = match[1]
        offset = match.end()
        if token == b'(':
            if len(stack) >= 64:
                raise ValueError('Excessive nesting in FETCH')
            child = []
            stack[-1].append(child)
            stack.append(child)
        elif token == b')':
            if len(stack) == 1:
                raise ValueError('Invalid FETCH list')
            stack.pop()
        elif token.startswith(b'{') and token.endswith(b'\r\n'):
            length = int(token[1:-3])
            end = offset + length
            if end > len(wire):
                raise ValueError('Incomplete IMAP literal')
            stack[-1].append(wire[offset:end])
            offset = end
        elif token.startswith(b'"'):
            stack[-1].append(re.sub(rb'\\(.)', rb'\1', token[1:-1]))
        elif token.upper() == b'NIL':
            stack[-1].append(None)
        else:
            stack[-1].append(token)
    if len(stack) != 1:
        raise ValueError('Unclosed FETCH list')
    return stack[0]


def internal_date(value):
    if value is None:
        return None
    raw = value.decode('ascii')
    match = re.fullmatch(r' *(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})', raw)
    if match is None:
        raise ValueError('Invalid INTERNALDATE')
    day, month, year, hour, minute, second, sign, zh, zm = match.groups()
    delta = timedelta(hours=int(zh), minutes=int(zm))
    zone = timezone(delta if sign == '+' else -delta)
    return datetime(int(year), MONTHS.index(month.title()) + 1, int(day), int(hour),
                    int(minute), int(second), tzinfo=zone).astimezone(timezone.utc).isoformat()


def imap_text(value):
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else ''


def mime_params(pairs):
    """Rebuild MIME parameter syntax so the email library decodes RFC 2231."""
    result = []
    if isinstance(pairs, list):
        for key, value in zip(pairs[::2], pairs[1::2]):
            key = imap_text(key)
            if re.fullmatch(r'[A-Za-z0-9_*-]+', key):
                value = re.sub(r'[\x00-\x1f\x7f]', '', imap_text(value))
                result.append(f'; {key}="' + value.replace('\\', '\\\\').replace('"', '\\"') + '"')
    return ''.join(result)


@dataclass(frozen=True)
class Part:
    section: str
    content_type: str
    encoding: str
    encoded_size: int | None
    name: str
    attachment: bool
    charset: str

    def metadata(self):
        return {'part_id': self.section, 'name': self.name or f'attachment-{self.section}',
                'content_type': self.content_type, 'encoded_size_bytes': self.encoded_size,
                'size_bytes': self.encoded_size if self.encoding in {'7bit', '8bit', 'binary'} else None}


def describe_part(body, section, multipart=False):
    if multipart:
        index = next(i for i, value in enumerate(body) if not isinstance(value, list))
        content_type = b'multipart/' + body[index]
        params = body[index + 1] if len(body) > index + 1 else None
        disposition = body[index + 2] if len(body) > index + 2 else None
        encoding, size = '7bit', None
    else:
        kind, subtype, params, _, _, encoding, size = body[:7]
        content_type = kind + b'/' + subtype
        encoding, size = imap_text(encoding).lower(), int(size)
        if size < 0:
            raise ValueError('Invalid BODYSTRUCTURE size')
        extension = 8 if kind.upper() == b'TEXT' else 10 if content_type.upper() == b'MESSAGE/RFC822' else 7
        disposition = body[extension + 1] if len(body) > extension + 1 else None
    mime = imap_text(content_type).lower()
    if not re.fullmatch(r'[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+', mime):
        raise ValueError('Invalid MIME type')
    headers = Message(policy=policy.default)
    headers['Content-Type'] = mime + mime_params(params)
    if isinstance(disposition, list) and len(disposition) == 2:
        name = imap_text(disposition[0]).lower()
        if re.fullmatch(r'[a-z0-9-]+', name):
            headers['Content-Disposition'] = name + mime_params(disposition[1])
    filename = headers.get_filename() or ''
    filename = re.sub(r'[\x00-\x1f\x7f]', '', filename)[:256]
    return Part(section, mime, encoding, size, filename,
                bool(filename) or headers.get_content_disposition() == 'attachment',
                headers.get_content_charset() or 'utf-8')


def message_parts(body, prefix=''):
    if not isinstance(body, list) or not body:
        raise ValueError('Missing BODYSTRUCTURE')
    if isinstance(body[0], list):
        if prefix:
            node = describe_part(body, prefix, multipart=True)
            if node.attachment:
                yield node
                return
        for index, child in enumerate(body, 1):
            if not isinstance(child, list):
                break
            section = f'{prefix}.{index}' if prefix else str(index)
            yield from message_parts(child, section)
    else:
        yield describe_part(body, prefix or '1')


def header_fields(attrs):
    raw = next((value for key, value in attrs.items() if key.startswith(b'BODY[HEADER.FIELDS ')), b'')
    message = BytesParser(policy=policy.default).parsebytes(raw or b'', headersonly=True)
    return {key: str(message.get(key, ''))[:1000] for key in ('from', 'to', 'subject', 'date')}


def transfer_decode(raw, encoding, truncated=False):
    if encoding == 'base64':
        compact = b''.join(raw.split())
        if truncated:
            compact = compact[:len(compact) // 4 * 4]
        return base64.b64decode(compact, validate=True)
    if encoding == 'quoted-printable':
        return quopri.decodestring(raw)
    if encoding in {'7bit', '8bit', 'binary'}:
        return raw
    raise ValueError('Unsupported transfer encoding')
