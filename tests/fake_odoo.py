"""Minimal stand-in for an Odoo server with Direct Print, for testing the agent.

usage: python fake_odoo.py <port> <token> <pdf file> <outdir>
Queues one PDF job for "Test Laser" and one ZPL job (2 copies) for "Test Zebra",
then writes what the agent reported to <outdir>/results.json.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, TOKEN, PDF, OUT = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
os.makedirs(OUT, exist_ok=True)
ZPL = b'^XA^CF0,40^FO30,30^FDNovator CI label^FS^XZ\n'
JOBS = [
    {'id': 1, 'printer': 'Test Laser', 'type': 'pdf', 'copies': 1, 'title': 'CI PDF', 'size': os.path.getsize(PDF)},
    {'id': 2, 'printer': 'Test Zebra', 'type': 'raw', 'copies': 2, 'title': 'CI ZPL', 'size': len(ZPL)},
]
state = {'sent': False, 'results': {}, 'hello': None}


def save():
    with open(os.path.join(OUT, 'results.json'), 'w') as f:
        json.dump(state, f, indent=1)


class H(BaseHTTPRequestHandler):
    def _auth(self):
        if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            self._send(401, {'error': 'invalid_token'})
            return False
        return True

    def _send(self, code, data, ctype='application/json'):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(n) or b'{}')

    def do_GET(self):
        if self.path.startswith('/web/login'):
            return self._send(200, b'ok', 'text/html')
        if not self._auth():
            return
        if self.path == '/nvp/agent/job/1/content':
            return self._send(200, open(PDF, 'rb').read(), 'application/pdf')
        if self.path == '/nvp/agent/job/2/content':
            return self._send(200, ZPL, 'application/octet-stream')
        self._send(404, {'error': 'not_found'})

    def do_POST(self):
        if not self._auth():
            return
        body = self._body()
        if self.path == '/nvp/agent/hello':
            state['hello'] = body
            save()
            return self._send(200, {'api': 1, 'agent': 'CI PC', 'company': 'Northwind', 'poll_seconds': 1})
        if self.path == '/nvp/agent/poll':
            jobs = [] if state['sent'] else JOBS
            state['sent'] = True
            return self._send(200, {'jobs': jobs})
        if self.path.startswith('/nvp/agent/job/') and self.path.endswith('/result'):
            state['results'][self.path.split('/')[4]] = body
            save()
            return self._send(200, {'state': 'done' if body.get('ok') else 'failed'})
        self._send(404, {'error': 'not_found'})

    def log_message(self, fmt, *args):
        sys.stderr.write('fake_odoo: ' + fmt % args + '\n')


ThreadingHTTPServer(('127.0.0.1', PORT), H).serve_forever()
