import imaplib
import ssl
from unittest.mock import MagicMock

import pytest

from imap_mcp.client import MailClient, MailError, Settings, folder_wire, folder_name
from imap_mcp.mime import METADATA_FETCH

PLAIN = b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "8BIT" %d 1)'
PDF = b'("APPLICATION" "PDF" NIL NIL NIL "BASE64" 8 NIL ("ATTACHMENT" ("FILENAME*" "utf-8\'\'Rechn%C3%BCng.pdf")))'


def meta(uid, body=None, headers=b'Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=\r\n\r\n'):
    if body is None:
        body = b'(' + (PLAIN % 5) + PDF + b' "MIXED")'
    prefix = (f'1 (INTERNALDATE " 1-Dec-2026 10:30:12 +0200" UID {uid} BODYSTRUCTURE '.encode() + body
              + b' BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)]<0> {' + str(len(headers)).encode() + b'}')
    return [(prefix, headers), b')']


def part(uid, section, data):
    return [(f'1 (BODY[{section}]<0> {{{len(data)}}}'.encode(), data), f' UID {uid})'.encode()]


@pytest.fixture
def mailbox(monkeypatch):
    conn = MagicMock()
    conn.login.return_value = ('OK', [])
    conn.select.return_value = ('OK', [b'2'])
    conn.response.return_value = ('UIDVALIDITY', [b'42'])
    conn.list.return_value = ('OK', [b'(\\HasNoChildren) "/" "INBOX"',
                                    b'(\\Noselect) "/" "Archive"'])
    def fake_uid(operation, ids, *args):
        if operation == 'SEARCH':
            return 'OK', [b'1 2 3']
        assert args == (METADATA_FETCH,)
        return 'OK', [row for uid in ids.split(',') for row in meta(int(uid))]
    conn.uid.side_effect = fake_uid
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
    assert result['uids'] == [3, 2] and result['total'] == 3 and result['next_cursor']
    first = result['messages'][0]
    assert first['folder'] == 'INBOX' and first['uidvalidity'] == '42'
    assert first['subject'] == 'Grüße'
    assert first['received_at'] == '2026-12-01T08:30:12+00:00'
    assert first['attachment_names'] == ['Rechnüng.pdf']
    conn.select.assert_called_once_with('"INBOX"', readonly=True)
    assert conn.uid.call_args_list[0].args == ('SEARCH', None, 'SUBJECT "a\\"b" SINCE 01-Dec-2026 UNSEEN')
    assert conn.uid.call_args_list[1].args == ('FETCH', '3,2', METADATA_FETCH)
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
    assert conn.uid.call_args_list[0].args == ('SEARCH', 'CHARSET', 'UTF-8', 'SUBJECT "Grüße"'.encode())


def test_search_paginates_over_100_and_includes_sent(mailbox):
    client, conn, _ = mailbox
    active = None

    def select(folder, readonly):
        nonlocal active
        assert readonly
        active = folder
        return 'OK', []

    conn.select.side_effect = select
    conn.list.return_value = ('OK', [b'(\\Sent) "/" "Gesendet"', b'() "/" "INBOX"'])

    def uid(operation, ids, *args):
        if operation == 'SEARCH':
            assert args == ('TO "you@example.net" TEXT "invoice" SINCE 01-Dec-2026 BEFORE 04-Dec-2026',) or args == (
                'UID 1:5 TO "you@example.net" TEXT "invoice" SINCE 01-Dec-2026 BEFORE 04-Dec-2026',)
            high = 105 if active == '"INBOX"' else 2
            return 'OK', [' '.join(map(str, range(1, high + 1))).encode()]
        return 'OK', [row for uid in ids.split(',') for row in meta(int(uid))]

    conn.uid.side_effect = uid
    filters = dict(all_folders=True, recipient='you@example.net', text='invoice',
                   since='2026-12-01', until='2026-12-03', limit=100)
    page = client.search(**filters)
    assert len(page['messages']) == 100
    assert page['messages'][-1]['uid'] == 6
    older = client.search(**filters, cursor=page['next_cursor'])
    assert [(item['folder'], item['uid']) for item in older['messages']] == [
        ('INBOX', 5), ('INBOX', 4), ('INBOX', 3), ('INBOX', 2), ('INBOX', 1), ('Gesendet', 2), ('Gesendet', 1)]
    assert older['next_cursor'] is None
    with pytest.raises(MailError, match='changed search'):
        client.search(**(filters | {'recipient': 'other@example.net'}), cursor=page['next_cursor'])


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
    conn.uid.side_effect = [('OK', meta(3)), ('OK', part(3, '1', b'hello'))]
    result = client.fetch(3, '42')
    assert result['text'] == 'hello'
    assert result['subject'] == 'Grüße'
    assert result['download_truncated'] is False
    assert conn.uid.call_args_list[1].args == ('FETCH', '3', '(UID BODY.PEEK[1]<0.65537>)')
    conn.select.assert_called_once_with('"INBOX"', readonly=True)


def test_fetch_truncation(mailbox):
    client, conn, _ = mailbox
    conn.uid.side_effect = [('OK', meta(1, PLAIN % 100)), ('OK', part(1, '1', b'x' * 41))]
    result = client.fetch(1, '42', max_bytes=40)
    assert result['download_truncated']
    assert result['text_truncated'] and 'truncated' in result['notice']
    assert len(result['text']) <= 40


def test_body_text_limit(mailbox):
    client, conn, _ = mailbox
    conn.uid.side_effect = [('OK', meta(1, PLAIN % 21000)), ('OK', part(1, '1', b'x' * 21000))]
    result = client.fetch(1, '42')
    assert result['text_truncated']
    assert len(result['text']) == 20000


def test_html_and_attachments_not_returned(mailbox):
    client, conn, _ = mailbox
    body = b'(("TEXT" "HTML" NIL NIL NIL "7BIT" 32 1)' + PDF + b' "MIXED")'
    conn.uid.side_effect = [('OK', meta(1, body))]
    assert client.fetch(1, '42')['text'] == ''
    conn.uid.assert_called_once_with('FETCH', '1', METADATA_FETCH)


def test_attachment_metadata_and_selective_download(mailbox):
    client, conn, _ = mailbox
    conn.uid.side_effect = [('OK', meta(1)), ('OK', meta(1)), ('OK', part(1, '2', b'JVBERg=='))]
    listed = client.attachments(1, '42')
    assert listed['attachments'] == [{'part_id': '2', 'name': 'Rechnüng.pdf', 'content_type': 'application/pdf',
                                       'encoded_size_bytes': 8, 'size_bytes': None}]
    info, raw = client.attachment(1, '42', '2')
    assert raw == b'%PDF' and info['size_bytes'] == 4
    assert conn.uid.call_args_list[-1].args == ('FETCH', '1', '(UID BODY.PEEK[2]<0.9>)')
    assert all(call.args[2] == METADATA_FETCH for call in conn.uid.call_args_list[:-1])


def test_attachment_plain_text_part_is_rejected(mailbox):
    client, conn, _ = mailbox
    conn.uid.side_effect = [('OK', meta(1))]
    with pytest.raises(MailError, match='Attachment not found'):
        client.attachment(1, '42', '1')
    conn.uid.assert_called_once_with('FETCH', '1', METADATA_FETCH)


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
    conn.uid.side_effect = [('OK', [None])]
    with pytest.raises(MailError, match='Message not found'):
        client.fetch(1, '42')


def test_missing_environment(monkeypatch):
    monkeypatch.delenv('IMAP_PASSWORD', raising=False)
    with pytest.raises(MailError, match='configuration'):
        Settings.from_env()


def test_secret_repr():
    assert 'test-secret' not in repr(Settings('example.com', 'user', 'test-secret'))
