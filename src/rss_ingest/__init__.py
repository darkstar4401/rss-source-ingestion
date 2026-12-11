"""One-shot RSS/Atom acquisition; no article fetching or downstream coupling."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urljoin, urlsplit
import uuid

import feedparser
import httpx


class SourceError(Exception):
    """Contains only a fixed, public-safe error code."""


def validate_url(url):
    if not isinstance(url, str) or any(ord(c) <= 32 for c in url):
        raise SourceError('invalid_url')
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment):
            raise ValueError
        _ = parsed.port
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise SourceError('invalid_url') from None
    return url


def load_sources(path):
    with Path(path).open('rb') as handle:
        data = handle.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError('registry too large')
    sources = json.loads(data)
    if not isinstance(sources, list) or not 1 <= len(sources) <= 100:
        raise ValueError('expected 1..100 sources')
    seen = set()
    for source in sources:
        if not isinstance(source, dict) or set(source) != {'id', 'url'}:
            raise ValueError('expected id and url')
        name = source['id']
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name)
                or name in seen):
            raise ValueError('invalid or duplicate id')
        seen.add(name)
        validate_url(source['url'])
    return sources


def fetch(client, url, max_bytes, deadline):
    started = time.monotonic()
    for _ in range(6):
        validate_url(url)
        if time.monotonic() - started > deadline:
            raise SourceError('deadline_exceeded')
        with client.stream('GET', url) as response:
            if time.monotonic() - started > deadline:
                raise SourceError('deadline_exceeded')
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get('location')
                if not location:
                    raise SourceError('http_error')
                url = urljoin(url, location)
                continue
            if response.status_code != 200:
                raise SourceError('http_error')
            # Do not allow decompression to allocate beyond the wire-size cap.
            if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                raise SourceError('unsupported_encoding')
            body = bytearray()
            for chunk in response.iter_raw():
                if time.monotonic() - started > deadline:
                    raise SourceError('deadline_exceeded')
                if len(body) + len(chunk) > max_bytes:
                    raise SourceError('response_too_large')
                body.extend(chunk)
            return bytes(body), url
    raise SourceError('too_many_redirects')


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS sources (
            source_id TEXT PRIMARY KEY, url TEXT NOT NULL, final_url TEXT NOT NULL,
            fetched_at TEXT NOT NULL, metadata_json TEXT NOT NULL, raw_feed BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(source_id),
            identity TEXT NOT NULL, metadata_json TEXT NOT NULL, content_hash TEXT NOT NULL,
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS outcomes (
            run_id TEXT NOT NULL, source_id TEXT NOT NULL, url TEXT NOT NULL,
            finished_at TEXT NOT NULL, outcome_json TEXT NOT NULL,
            PRIMARY KEY (run_id, source_id)
        );
    ''')


def store(db, source, body, final_url, now):
    parsed = feedparser.parse(body, sanitize_html=False, resolve_relative_uris=False)
    if parsed.bozo or parsed.version not in ('rss10', 'rss20', 'rss091n', 'rss091u',
                                             'rss092', 'rss093', 'rss094', 'atom10', 'atom03'):
        raise SourceError('malformed_feed')
    counts = {'inserted': 0, 'updated': 0, 'unchanged': 0}
    with db:
        db.execute('''INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET url=excluded.url,
            final_url=excluded.final_url, fetched_at=excluded.fetched_at,
            metadata_json=excluded.metadata_json, raw_feed=excluded.raw_feed''',
                   (source['id'], source['url'], final_url, now, encode(parsed.feed), body))
        for entry in parsed.entries:
            metadata = encode(entry)
            identity = entry.get('id') or entry.get('link') or 'sha256:' + digest(metadata)
            item_id = digest(encode([source['id'], identity]))
            content_hash = digest(metadata)
            old = db.execute('SELECT content_hash FROM items WHERE item_id=?',
                             (item_id,)).fetchone()
            outcome = 'inserted' if old is None else ('unchanged' if old[0] == content_hash else 'updated')
            counts[outcome] += 1
            db.execute('''INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET metadata_json=excluded.metadata_json,
                content_hash=excluded.content_hash, last_seen=excluded.last_seen,
                updated_at=CASE WHEN items.content_hash != excluded.content_hash
                    THEN excluded.updated_at ELSE items.updated_at END''',
                       (item_id, source['id'], identity, metadata, content_hash, now, now, now))
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources', required=True, help='operator-trusted JSON registry')
    parser.add_argument('--state', required=True, help='SQLite file in an existing writable directory')
    parser.add_argument('--timeout', type=float, default=10, help='per-operation HTTP timeout seconds')
    parser.add_argument('--deadline', type=float, default=60, help='per-source elapsed acquisition budget')
    parser.add_argument('--max-bytes', type=int, default=2 * 1024 * 1024, help='maximum uncompressed feed bytes')
    args = parser.parse_args(argv)
    try:
        if (not all(math.isfinite(v) and 0 < v <= 300 for v in (args.timeout, args.deadline))
                or not 1 <= args.max_bytes <= 16 * 1024 * 1024):
            raise ValueError('invalid bounds')
        sources = load_sources(args.sources)
    except (OSError, ValueError, SourceError):
        print(encode({'error': 'config_error'}), file=sys.stderr)
        return 2
    db = None
    try:
        db = sqlite3.connect(args.state, timeout=5)
        db.execute('PRAGMA foreign_keys=ON')
        initialize(db)
        failed = False
        run_id = str(uuid.uuid4())
        with httpx.Client(timeout=args.timeout, follow_redirects=False, trust_env=False,
                          headers={'User-Agent': 'rss-source-ingestion/0.1',
                                   'Accept-Encoding': 'identity'}) as client:
            for source in sources:
                result = {'source_id': source['id'], 'run_id': run_id, 'status': 'ok'}
                try:
                    body, final_url = fetch(client, source['url'], args.max_bytes, args.deadline)
                    now = datetime.now(timezone.utc).isoformat()
                    result.update(store(db, source, body, final_url, now))
                except (SourceError, httpx.HTTPError, httpx.InvalidURL) as exc:
                    failed = True
                    result.update(status='error', error=str(exc) if isinstance(exc, SourceError) else 'network_error')
                with db:
                    db.execute('INSERT INTO outcomes VALUES (?, ?, ?, ?, ?)',
                               (run_id, source['id'], source['url'],
                                datetime.now(timezone.utc).isoformat(), encode(result)))
                print(encode(result), flush=True)
        return 1 if failed else 0
    except (sqlite3.Error, OSError):
        print(encode({'error': 'state_error'}), file=sys.stderr)
        return 2
    finally:
        if db is not None:
            db.close()
