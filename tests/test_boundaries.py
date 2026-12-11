"""Boundary tests use the real parser; transport mocks only for precise framing."""
import json
import sqlite3
import time

import httpx
import pytest

from rss_ingest import SourceError, fetch, initialize, main, store
from test_ingest import RSS, invoke, rows, server  # noqa: F401


def test_deadline_covers_empty_response_headers():
    def respond(request):
        time.sleep(0.03)
        return httpx.Response(200, stream=httpx.ByteStream(b''))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(SourceError, match='deadline_exceeded'):
            fetch(client, 'https://example.org', 100, 0.01)


def test_redirect_success_and_loop():
    def respond(request):
        if request.url.path == '/start':
            return httpx.Response(302, headers={'location': '/feed'})
        if request.url.path == '/loop':
            return httpx.Response(302, headers={'location': '/loop'})
        return httpx.Response(200, stream=httpx.ByteStream(RSS))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert fetch(client, 'https://example.org/start', len(RSS), 1) == (RSS, 'https://example.org/feed')
        with pytest.raises(SourceError, match='too_many_redirects'):
            fetch(client, 'https://example.org/loop', 100, 1)


def test_malformed_refresh_keeps_previous_state(tmp_path, server):
    base, routes = server
    config = [{'id': 'rss', 'url': base + '/rss'}]
    assert invoke(tmp_path, config).returncode == 0
    routes['/rss'] = (200, b'<rss><channel><item><guid>new</guid></item>')
    assert invoke(tmp_path, config).returncode == 1
    assert rows(tmp_path, 'SELECT raw_feed FROM sources') == [(RSS,)]
    assert rows(tmp_path, 'SELECT count(*) FROM items') == [(1,)]


def test_no_id_no_link_fallback_and_repeat(tmp_path):
    body = RSS.replace(b'<guid>stable-1</guid>', b'').replace(b'<link>https://example.org/1</link>', b'')
    with sqlite3.connect(tmp_path / 'db') as db:
        initialize(db)
        source = {'id': 'rss', 'url': 'https://example.org/feed'}
        assert store(db, source, body, source['url'], 'first')['inserted'] == 1
        assert store(db, source, body, source['url'], 'second')['unchanged'] == 1
        assert db.execute('SELECT first_seen, last_seen FROM items').fetchone() == ('first', 'second')


@pytest.mark.parametrize('data', [b'{bad', b'\xff', b' ' * (1024 * 1024 + 1)])
def test_invalid_json_and_registry_size(tmp_path, data, capsys):
    path = tmp_path / 'config.json'
    path.write_bytes(data)
    assert main(['--sources', str(path), '--state', str(tmp_path / 'db')]) == 2
    assert json.loads(capsys.readouterr().err) == {'error': 'config_error'}


@pytest.mark.parametrize('args', [['--timeout', 'nan'], ['--deadline', '0'], ['--max-bytes', '0']])
def test_invalid_bounds(tmp_path, args):
    path = tmp_path / 'config.json'
    path.write_text('[{"id":"x","url":"https://example.org"}]')
    assert main(['--sources', str(path), '--state', str(tmp_path / 'db'), *args]) == 2
    assert not (tmp_path / 'db').exists()


def test_connection_refused_is_safe(tmp_path, capsys, monkeypatch):
    def refused(*args, **kwargs):
        raise httpx.ConnectError('SECRET URL')
    monkeypatch.setattr(httpx.Client, 'send', refused)
    path = tmp_path / 'config.json'
    path.write_text('[{"id":"x","url":"https://example.org/?secret=SECRET"}]')
    assert main(['--sources', str(path), '--state', str(tmp_path / 'db')]) == 1
    output = capsys.readouterr()
    assert 'SECRET' not in output.out + output.err
    assert json.loads(output.out)['error'] == 'network_error'
