import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

RSS = b'''<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>Example</title><link>https://example.org</link><description>Feed</description><item><guid>stable-1</guid><title>First</title><link>https://example.org/1</link><description>Summary</description><content:encoded><![CDATA[<p>Full feed content</p>]]></content:encoded></item></channel></rss>'''
ATOM = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"><id>yt:channel:example</id><title>Channel</title><entry><id>yt:video:abc123</id><yt:videoId>abc123</yt:videoId><yt:channelId>channel123</yt:channelId><title>Video</title><link rel="alternate" href="https://www.youtube.com/watch?v=abc123"/><author><name>Creator</name></author><published>2026-01-01T00:00:00Z</published><media:group><media:description>Video description</media:description><media:thumbnail url="https://example.org/thumb.jpg"/></media:group></entry></feed>'''


@pytest.fixture
def server():
    routes = {'/rss': (200, RSS), '/atom': (200, ATOM)}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/slow':
                time.sleep(0.3)
            status, body = routes.get(self.path, (404, b'not found'))
            self.send_response(status)
            if self.path == '/redirect':
                self.send_header('Location', 'file:///etc/passwd')
            if self.path == '/compressed':
                self.send_header('Content-Encoding', 'gzip')
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def log_message(self, format, *args):
            pass

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{httpd.server_port}', routes
    httpd.shutdown()
    thread.join()
    httpd.server_close()


def invoke(tmp_path, sources, *extra):
    registry = tmp_path / 'sources.json'
    registry.write_text(json.dumps(sources))
    result = subprocess.run(
        [sys.executable, '-m', 'rss_ingest', '--sources', str(registry),
         '--state', str(tmp_path / 'state.sqlite'), *extra],
        text=True, capture_output=True, timeout=15,
        env={**os.environ, 'PYTHONPATH': str(Path(__file__).parents[1] / 'src')},
    )
    return result


def rows(tmp_path, query):
    with sqlite3.connect(tmp_path / 'state.sqlite') as db:
        return db.execute(query).fetchall()


def test_rss_durable_duplicate_update_and_provenance(tmp_path, server):
    base, routes = server
    sources = [{'id': 'rss', 'url': base + '/rss'}]
    first = invoke(tmp_path, sources)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)['inserted'] == 1
    item = rows(tmp_path, 'SELECT item_id, metadata_json, first_seen FROM items')[0]
    assert 'Full feed content' in item[1]
    assert rows(tmp_path, 'SELECT url, raw_feed FROM sources')[0] == (base + '/rss', RSS)
    second = invoke(tmp_path, sources)
    assert second.returncode == 0
    assert json.loads(second.stdout)['unchanged'] == 1
    routes['/rss'] = (200, RSS.replace(b'First', b'Updated'))
    third = invoke(tmp_path, sources)
    assert third.returncode == 0
    assert json.loads(third.stdout)['updated'] == 1
    updated = rows(tmp_path, 'SELECT item_id, metadata_json, first_seen FROM items')[0]
    assert updated[0] == item[0] and updated[2] == item[2]
    assert json.loads(updated[1])['title'] == 'Updated'
    assert rows(tmp_path, 'SELECT count(*) FROM outcomes') == [(3,)]


def test_youtube_atom_metadata(tmp_path, server):
    base, _ = server
    result = invoke(tmp_path, [{'id': 'youtube', 'url': base + '/atom'}])
    assert result.returncode == 0, result.stderr
    metadata = json.loads(rows(tmp_path, 'SELECT metadata_json FROM items')[0][0])
    assert metadata['yt_videoid'] == 'abc123'
    assert metadata['yt_channelid'] == 'channel123'
    assert metadata['author'] == 'Creator'
    assert metadata['media_thumbnail'][0]['url'] == 'https://example.org/thumb.jpg'
    assert 'Video description' in json.dumps(metadata)


@pytest.mark.parametrize('path,body,status,extra,error', [
    ('/bad', b'<rss><broken>', 200, [], 'malformed_feed'),
    ('/html', b'<html>not a feed</html>', 200, [], 'malformed_feed'),
    ('/large', RSS, 200, ['--max-bytes', '100'], 'response_too_large'),
    ('/missing', b'SECRET', 503, [], 'http_error'),
    ('/slow', RSS, 200, ['--timeout', '0.05'], 'network_error'),
    ('/redirect', b'', 302, [], 'invalid_url'),
    ('/compressed', b'not gzip', 200, [], 'unsupported_encoding'),
])
def test_failure_isolated_and_recorded(tmp_path, server, path, body, status, extra, error):
    base, routes = server
    routes[path] = (status, body)
    result = invoke(tmp_path, [{'id': 'bad', 'url': base + path},
                               {'id': 'good', 'url': base + '/rss'}], *extra)
    assert result.returncode == 1, result.stderr
    outcomes = [json.loads(line) for line in result.stdout.splitlines()]
    assert outcomes[0]['error'] == error
    assert 'SECRET' not in result.stdout + result.stderr
    assert rows(tmp_path, 'SELECT count(*) FROM outcomes') == [(2,)]
    if path != '/large':
        assert outcomes[1]['inserted'] == 1


@pytest.mark.parametrize('sources', [
    {}, [], [{'id': 'x', 'url': 'file:///etc/passwd'}],
    [{'id': 'x', 'url': 'https://user:SECRET@example.org'}],
    [{'id': 'bad\nname', 'url': 'https://example.org'}],
    [{'id': 'x', 'url': 'https://example.org'}, {'id': 'x', 'url': 'https://example.org/2'}],
    [{'id': 'x', 'url': 'https://example.org:bad'}],
])
def test_invalid_config_has_safe_error_and_no_state(tmp_path, sources):
    result = invoke(tmp_path, sources)
    assert result.returncode == 2
    assert 'SECRET' not in result.stdout + result.stderr
    assert not (tmp_path / 'state.sqlite').exists()


def test_source_namespaces_and_fallback_ids(tmp_path, server):
    base, routes = server
    routes['/rss'] = (200, RSS.replace(b'<guid>stable-1</guid>', b''))
    sources = [{'id': name, 'url': base + '/rss'} for name in ('a', 'b')]
    assert invoke(tmp_path, sources).returncode == 0
    assert invoke(tmp_path, sources).returncode == 0
    assert rows(tmp_path, 'SELECT count(DISTINCT item_id) FROM items') == [(2,)]


def test_empty_valid_feed(tmp_path, server):
    base, routes = server
    routes['/empty'] = (200, b'<rss version="2.0"><channel><title>Empty</title><description>Empty</description><link>https://example.org</link></channel></rss>')
    result = invoke(tmp_path, [{'id': 'empty', 'url': base + '/empty'}])
    assert result.returncode == 0
    assert json.loads(result.stdout)['inserted'] == 0


def test_unreadable_config_and_state_failure(tmp_path, server):
    base, _ = server
    (tmp_path / 'state.sqlite').mkdir()
    result = invoke(tmp_path, [{'id': 'rss', 'url': base + '/rss'}])
    assert result.returncode == 2
    assert 'state_error' in result.stderr
    result = subprocess.run([sys.executable, '-m', 'rss_ingest', '--sources',
                             str(tmp_path / 'missing'), '--state', str(tmp_path / 'other')],
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert 'config_error' in result.stderr
