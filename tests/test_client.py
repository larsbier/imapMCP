import imaplib
import ssl
from unittest.mock import MagicMock

import pytest

from imap_mcp.client import MailClient, MailError, Settings, folder_wire, folder_name


@pytest.fixture
def mailbox(monkeypatch):
    conn = MagicMock()
    conn.login.return_value = ('OK', [])
    conn.select.return_value = ('OK', [b'2'])
    conn.response.return_value = ('UIDVALIDITY', [b'42'])
    conn.list.return_value = ('OK', [b'(\\HasNoChildren) "/" "INBOX"',
                                    b'(\\Noselect) "/" "Archive"'])
    conn.uid.return_value = ('OK', [b'1 2 3'])
    factory = MagicMock(return_value=conn)
    monkeypatch.setattr('imap_mcp.client.imaplib.IMAP4_SSL', factory)
    return MailClient(Settings('imap.example.com', 'test-user', 'test-secret')), conn, factory


def test_tls_verified_and_logout(mailbox):
    client, conn, factory = mailbox
    assert len(client.folders()['folders']) == 2
    context = factory.call_args.kwargs['ssl_context']
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert factory.call_args.kwargs['timeout'] == 20
    conn.logout.assert_called_once()
    conn.close.assert_not_called()


def test_tls_failure_has_no_sensitive_details(mailbox):
    client, _, factory = mailbox
    factory.side_effect = ssl.SSLCertVerificationError('test-secret')
    with pytest.raises(MailError, match='IMAPS operation failed') as exc:
        client.folders()
    assert 'test-secret' not in str(exc.value)


def test_search_readonly_and_limits(mailbox):
    client, conn, _ = mailbox
    result = client.search(limit=2, subject='a"b', since='2026-12-01', unseen=True)
    assert result == {'folder': 'INBOX', 'uidvalidity': '42', 'uids': [3, 2], 'total': 3, 'truncated': True}
    conn.select.assert_called_once_with('"INBOX"', readonly=True)
    conn.uid.assert_called_once_with('SEARCH', None, 'SUBJECT "a\\"b" SINCE 01-Dec-2026 UNSEEN')
    conn.close.assert_not_called()


def test_imaplib_readonly_select_really_sends_examine(monkeypatch):
    conn = object.__new__(imaplib.IMAP4)
    conn._encoding = 'ascii'
    conn.untagged_responses = {}
    command = MagicMock(return_value=('OK', [b'1']))
    monkeypatch.setattr(conn, '_simple_command', command)
    monkeypatch.setattr(conn, '_untagged_response', lambda typ, data, name: (typ, data))
    conn.select('"INBOX"', readonly=True)
    command.assert_called_once()
    name, folder = command.call_args.args
    assert name == 'EXAMINE'
    # Recent Python maintenance releases normalize the argument to bytes.
    assert folder in ('"INBOX"', b'"INBOX"')


def test_unicode_search(mailbox):
    client, conn, _ = mailbox
    client.search(subject='Grüße')
    conn.uid.assert_called_once_with('SEARCH', 'CHARSET', 'UTF-8', 'SUBJECT "Grüße"'.encode())


@pytest.mark.parametrize('name', ['INBOX', 'A & B', 'Entwürfe', '日本語', 'a"b\\c'])
def test_folder_encoding_roundtrip(name):
    assert folder_name(folder_wire(name)) == name


def test_list_unicode_and_literal(mailbox):
    client, conn, _ = mailbox
    wire = folder_wire('Entwürfe').encode()
    conn.list.return_value = ('OK', [(b'(\\HasNoChildren) "/" {12}', wire), b''])
    result = client.folders(limit=10)
    assert result['folders'][0]['name'] == 'Entwürfe'


def test_folder_listing_limit(mailbox):
    client, _, _ = mailbox
    result = client.folders(limit=1)
    assert len(result['folders']) == 1
    assert result['possibly_more']


@pytest.mark.parametrize('operation', ['list', 'login', 'select'])
def test_rejected_operation_cleans_up(mailbox, operation):
    client, conn, _ = mailbox
    getattr(conn, operation).return_value = ('NO', [b'private provider response'])
    with pytest.raises(MailError, match='provider rejected'):
        client.search() if operation == 'select' else client.folders()
    conn.logout.assert_called_once()


@pytest.mark.parametrize('key,value', [('IMAP_PORT', 'bad'), ('IMAP_PORT', '0'),
                                      ('IMAP_TIMEOUT', '121'), ('IMAP_HOST', 'https://example.com')])
def test_environment_validation(monkeypatch, key, value):
    for name, setting in {'IMAP_HOST': 'imap.example.com', 'IMAP_USERNAME': 'test', 'IMAP_PASSWORD': 'test-secret'}.items():
        monkeypatch.setenv(name, setting)
    monkeypatch.setenv(key, value)
    with pytest.raises(MailError, match='configuration') as exc:
        Settings.from_env()
    assert value not in str(exc.value)


@pytest.mark.parametrize('kwargs', [{'limit': 0}, {'limit': 101}, {'folder': 'INBOX\r\nEXPUNGE'},
                                   {'subject': 'a\nSTORE'}, {'since': 'bad-date'}])
def test_invalid_inputs(mailbox, kwargs):
    client, conn, _ = mailbox
    with pytest.raises(MailError):
        client.search(**kwargs)
    conn.uid.assert_not_called()


def test_fetch_peek_and_mime(mailbox):
    client, conn, _ = mailbox
    raw = (b'Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=\r\n'
           b'Content-Type: text/plain; charset=utf-8\r\n\r\nhello')
    conn.uid.return_value = ('OK', [(b'1 (UID 3 BODY[] {100}', raw), b')'])
    result = client.fetch(3, '42')
    assert result['text'] == 'hello'
    assert result['subject'] == 'Grüße'
    assert result['download_truncated'] is False
    conn.uid.assert_called_once_with('FETCH', '3', '(UID BODY.PEEK[]<0.65537>)')
    conn.select.assert_called_once_with('"INBOX"', readonly=True)


def test_fetch_truncation(mailbox):
    client, conn, _ = mailbox
    conn.uid.return_value = ('OK', [(b'1', b'Subject: a\r\n\r\n' + b'x' * 100)])
    result = client.fetch(1, '42', max_bytes=40)
    assert result['download_truncated']
    assert len(result['text']) <= 40


def test_body_text_limit(mailbox):
    client, conn, _ = mailbox
    conn.uid.return_value = ('OK', [(b'1', b'\r\n' + b'x' * 21000)])
    result = client.fetch(1, '42')
    assert result['text_truncated']
    assert len(result['text']) == 20000


def test_html_and_attachments_not_returned(mailbox):
    client, conn, _ = mailbox
    raw = (b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=X\r\n\r\n'
           b'--X\r\nContent-Type: text/html\r\n\r\n<script>bad</script>\r\n'
           b'--X\r\nContent-Type: text/plain\r\nContent-Disposition: attachment\r\n\r\nsecret attachment\r\n--X--\r\n')
    conn.uid.return_value = ('OK', [(b'1', raw)])
    assert client.fetch(1, '42')['text'] == ''


@pytest.mark.parametrize('kwargs', [{'uid': 0}, {'uid': True}, {'uid': '1 STORE'}, {'max_bytes': 262145}, {'uidvalidity': '41'}])
def test_fetch_rejects_bad_or_stale_uid(mailbox, kwargs):
    client, conn, _ = mailbox
    args = {'uid': 1, 'uidvalidity': '42'} | kwargs
    with pytest.raises(MailError):
        client.fetch(**args)
    conn.uid.assert_not_called()


def test_provider_failure_redacted_and_logout(mailbox):
    client, conn, _ = mailbox
    conn.uid.side_effect = imaplib.IMAP4.error('test-secret private contents')
    with pytest.raises(MailError) as exc:
        client.search()
    assert 'test-secret' not in str(exc.value)
    conn.logout.assert_called_once()


def test_missing_message(mailbox):
    client, conn, _ = mailbox
    conn.uid.return_value = ('OK', [None])
    with pytest.raises(MailError, match='Message not found'):
        client.fetch(1, '42')


def test_missing_environment(monkeypatch):
    monkeypatch.delenv('IMAP_PASSWORD', raising=False)
    with pytest.raises(MailError, match='configuration'):
        Settings.from_env()


def test_secret_repr():
    assert 'test-secret' not in repr(Settings('example.com', 'user', 'test-secret'))
