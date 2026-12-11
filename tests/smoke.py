"""Exercise installed CLI twice over loopback and inspect durable SQLite state."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid

from test_ingest import RSS, ATOM


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', help='also exercise this local Docker image (Linux host networking)')
    args = parser.parse_args()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(ATOM if self.path == '/atom' else RSS)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix='rss-smoke-') as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            sources = [{'id': kind, 'url': f'http://127.0.0.1:{server.server_port}/{kind}'}
                       for kind in ('rss', 'atom')]
            config = root / 'sources.json'
            config.write_text(json.dumps(sources))
            command = [str(Path(sys.executable).parent / 'rss-ingest'), '--sources', str(config),
                       '--state', str(root / 'state.sqlite')]
            for index in range(2):
                result = subprocess.run(command, text=True, capture_output=True, check=True)
                print(result.stdout, end='')
                outcomes = [json.loads(line) for line in result.stdout.splitlines()]
                assert len(outcomes) == 2
                assert all(row['inserted' if index == 0 else 'unchanged'] == 1 for row in outcomes)
            with sqlite3.connect(root / 'state.sqlite') as db:
                counts = {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                          for table in ('sources', 'items', 'outcomes')}
                assert counts == {'sources': 2, 'items': 2, 'outcomes': 4}
                assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
                print('local SQLite:', json.dumps(counts), 'integrity_check=ok')
            if args.image:
                volume = 'rss-smoke-' + uuid.uuid4().hex
                subprocess.run(['docker', 'volume', 'create', volume], check=True, capture_output=True)
                try:
                    command = ['docker', 'run', '--rm', '--read-only', '--cap-drop', 'ALL',
                               '--security-opt', 'no-new-privileges', '--network', 'host',
                               '-v', f'{volume}:/state', '-v', f'{config}:/config/sources.json:ro', args.image]
                    for index in range(2):
                        result = subprocess.run(command, text=True, capture_output=True, check=True)
                        print(result.stdout, end='')
                        outcomes = [json.loads(line) for line in result.stdout.splitlines()]
                        assert len(outcomes) == 2
                        assert all(row['inserted' if index == 0 else 'unchanged'] == 1 for row in outcomes)
                    probe = "import sqlite3,json,os; d=sqlite3.connect('/state/feeds.sqlite'); c={t:d.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('sources','items','outcomes')}; assert c=={'sources':2,'items':2,'outcomes':4}; assert d.execute('PRAGMA integrity_check').fetchone()==('ok',); assert os.getuid()==10001; print(json.dumps(c), 'integrity_check=ok uid=10001')"
                    result = subprocess.run(['docker', 'run', '--rm', '--read-only', '--network', 'none',
                                             '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                                             '-v', f'{volume}:/state', '--entrypoint', 'python', args.image,
                                             '-c', probe], text=True, capture_output=True, check=True)
                    print('container SQLite:', result.stdout.strip())
                finally:
                    subprocess.run(['docker', 'volume', 'rm', volume], check=True, capture_output=True)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == '__main__':
    main()
