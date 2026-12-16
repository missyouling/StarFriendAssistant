import base64
import json
from decimal import Decimal
from queue import SimpleQueue
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from desktop_support import (GITEE_SUPPORTERS_URL, MAX_ROSTER_BYTES, RejectRosterRedirect, fetch_public_supporters, load_public_supporters,
                             parse_supporters, public_supporters_url, validate_supporters_url)


URL = 'https://public.example.org/supporters.json'


@pytest.mark.parametrize('url', (
    'http://public.example.org/supporters.json', 'https://secret@public.example.org/roster',
    'https://public.example.org/roster?token=test', 'https://public.example.org:1234/roster',
    'https://localhost/roster', 'https://127.0.0.1/roster', 'https://[::1]/roster', 'https://0177.0.0.1/roster',
    'https://phone.internal/roster', 'https://public.example.org\\attacker.example/roster',
))
def test_url_requires_public_https_without_credentials(url):
    with pytest.raises(ValueError):
        validate_supporters_url(url)


def test_configuration_uses_bounded_file_and_explicit_override(tmp_path, monkeypatch):
    monkeypatch.delenv('STARFRIEND_SUPPORTERS_URL', raising=False)
    assert public_supporters_url(tmp_path) is None
    conf = tmp_path / 'supporters-public.json'
    conf.write_text(json.dumps({'url': URL}), encoding='utf-8')
    assert public_supporters_url(tmp_path) == URL
    monkeypatch.setenv('STARFRIEND_SUPPORTERS_URL', 'https://public.example.net/roster')
    assert public_supporters_url(tmp_path) == 'https://public.example.net/roster'
    monkeypatch.delenv('STARFRIEND_SUPPORTERS_URL')
    conf.write_bytes(b' ' * 4097)
    with pytest.raises(ValueError):
        public_supporters_url(tmp_path)


def test_valid_public_list_sorts_and_ignores_non_display_fields():
    assert parse_supporters(b'[{"name":"test","amount":"5.50","id":"ignored"},{"amount":100}]', strict=True) == [
        ('匿名支持者', Decimal(100)), ('test', Decimal('5.50')),
    ]
    assert parse_supporters(b'[]', strict=True) == []
    with pytest.raises(ValueError):
        parse_supporters(b'[{"amount":5},{"amount":"-1"}]', strict=True)


@pytest.mark.parametrize('response_headers,chunks', (
    ({'Content-Length': str(MAX_ROSTER_BYTES + 1)}, [b'[]']),
    ({}, ([b'a' * 8192] * 8 + [b'1'])),
    ({'Content-Encoding': 'gzip'}, [b'[]']),
))
def test_public_fetch_caps_input_even_without_length(response_headers, chunks):
    response = Mock(status=200, headers=response_headers)
    response.read1.side_effect = chunks
    with patch('desktop_support.build_opener') as opener:
        opener.return_value.open.return_value.__enter__.return_value = response
        with pytest.raises(ValueError):
            fetch_public_supporters(URL)


def test_fetch_uses_read_only_request_with_no_redirects():
    response = Mock(status=200, headers={})
    response.read1.side_effect = [b'[{"amount":1}]', b'']
    with patch('desktop_support.build_opener') as opener:
        opener.return_value.open.return_value.__enter__.return_value = response
        assert fetch_public_supporters(URL) == [('匿名支持者', Decimal(1))]
        request = opener.return_value.open.call_args.args[0]
        assert request.get_method() == 'GET'
        assert not request.has_header('Authorization')
        assert not request.has_header('Cookie')
        handler = opener.call_args.args[1]
        assert isinstance(handler, RejectRosterRedirect)
        with pytest.raises(HTTPError):
            handler.redirect_request(request, None, 302, '', {}, 'http://public.example.net/other')


def test_gitee_public_file_is_decoded_without_redirects_or_auth():
    item = {'type': 'file', 'encoding': 'base64', 'path': 'supporters.json',
            'content': base64.b64encode(b'[{"amount":20}]').decode('ascii')}
    response = Mock(status=200, headers={})
    with patch('desktop_support.build_opener') as opener:
        opener.return_value.open.return_value.__enter__.return_value = response
        response.read1.side_effect = [json.dumps(item).encode(), b'']
        assert fetch_public_supporters(GITEE_SUPPORTERS_URL) == [('匿名支持者', Decimal(20))]
        assert not opener.return_value.open.call_args.args[0].has_header('Authorization')
        for invalid in ({**item, 'path': 'other.json'}, {**item, 'content': 'not base64!'}):
            response.read1.side_effect = [json.dumps(invalid).encode(), b'']
            with pytest.raises(ValueError):
                fetch_public_supporters(GITEE_SUPPORTERS_URL)


def test_worker_only_accesses_network_when_configured(tmp_path, monkeypatch):
    monkeypatch.delenv('STARFRIEND_SUPPORTERS_URL', raising=False)
    result = SimpleQueue()
    with patch('desktop_support.fetch_public_supporters') as fetch:
        load_public_supporters(tmp_path, result)
        assert result.get_nowait() == ('unconfigured', None)
        fetch.assert_not_called()
        monkeypatch.setenv('STARFRIEND_SUPPORTERS_URL', URL)
        fetch.side_effect = OSError('offline')
        load_public_supporters(tmp_path, result)
        assert result.get_nowait() == ('offline', None)


@pytest.mark.parametrize('failure', (TimeoutError, ValueError, OSError))
def test_worker_uses_github_only_when_primary_fails(tmp_path, monkeypatch, failure):
    monkeypatch.delenv('STARFRIEND_SUPPORTERS_URL', raising=False)
    fallback = 'https://raw.githubusercontent.com/weiv123/StarFriendAssistant/main/docs/supporters.json'
    (tmp_path / 'supporters-public.json').write_text(json.dumps({
        'url': URL, 'fallback_url': fallback,
    }), encoding='utf-8')
    result = SimpleQueue()
    with patch('desktop_support.fetch_public_supporters') as fetch:
        fetch.return_value = []
        load_public_supporters(tmp_path, result)
        assert result.get_nowait() == ('online', [])
        assert [call.args for call in fetch.call_args_list] == [(URL,)]
        fetch.reset_mock()
        entries = [('test', Decimal(20))]
        fetch.side_effect = [failure('unavailable'), entries]
        load_public_supporters(tmp_path, result)
        assert result.get_nowait() == ('online', entries)
        assert [call.args for call in fetch.call_args_list] == [(URL,), (fallback,)]
        fetch.reset_mock()
        monkeypatch.setenv('STARFRIEND_SUPPORTERS_URL', fallback)
        fetch.side_effect = OSError('offline')
        load_public_supporters(tmp_path, result)
        assert result.get_nowait() == ('offline', None)
        fetch.assert_called_once_with(fallback)
