"""Stand-in for an Odoo server with the Pakistan Tax secure backup, plus a stand-in tax
authority, for testing the agent's relay.

usage: python fake_relay.py <odoo port> <authority port> <agent token> <outdir>

Odoo hands out three jobs: one the authority answers, one whose authority cannot be
reached (connection refused: never sent), and the same first job again with the same key
(the agent must not post it twice). The authority's token is "auth-secret-token": the
check makes sure it never lands on disk. Writes <outdir>/results.json.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ODOO_PORT, AUTH_PORT, TOKEN, OUT = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
os.makedirs(OUT, exist_ok=True)
SECRET = 'auth-secret-token'
state = {'hello': None, 'claims': 0, 'results': [], 'authority_posts': [], 'wake_claims': []}
lock = threading.Lock()


def job(n, port, usin):
    return {'job': n, 'nonce': 'key-%d' % n, 'usin': usin, 'authority': 'fbr_di', 'method': 'POST',
            'url': 'http://127.0.0.1:%d/di_data/v1/di/postinvoicedata_sb' % port,
            'headers': {'Authorization': 'Bearer ' + SECRET, 'Content-Type': 'application/json'},
            'body': {'invoiceType': 'Sale Invoice', 'usin': usin, 'items': [{'hsCode': '6109.1000'}]},
            'timeout': 10}


QUEUE = [[job(1, AUTH_PORT, 'INV/2026/00021'), job(2, 9, 'INV/2026/00022')], [job(1, AUTH_PORT, 'INV/2026/00021')]]


def save():
    with open(os.path.join(OUT, 'results.json'), 'w') as f:
        json.dump(state, f, indent=1)


class Odoo(BaseHTTPRequestHandler):
    def _send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, {})

    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            return self._send(401, {'error': 'invalid_token'})
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        with lock:
            if self.path == '/pk_tax_relay/v1/hello':
                state['hello'] = body
                save()
                return self._send(200, {'api': 1, 'agent': 'CI PC', 'company': 'FashionStudio', 'poll_seconds': 5,
                                        'journals': [{'id': 1, 'name': 'Wholesale', 'authority': 'fbr_di'}]})
            if self.path == '/pk_tax_relay/v1/claim':
                if body.get('job'):
                    state['wake_claims'].append(body['job'])
                    save()
                    return self._send(200, {'jobs': [job(int(body['job']), AUTH_PORT, 'POS/0042')]})
                jobs = QUEUE[state['claims']] if state['claims'] < len(QUEUE) else []
                state['claims'] += 1
                save()
                return self._send(200, {'jobs': jobs})
            if self.path == '/pk_tax_relay/v1/result':
                state['results'].append(body)
                save()
                ok = body.get('outcome') == 'answered'
                return self._send(200, {'state': 'posted' if ok else 'failed', 'number': 'DI123' if ok else False,
                                        'relay': 'queued' if body.get('outcome') == 'unsent' else 'done'})
        self._send(404, {'error': 'not_found'})

    def log_message(self, fmt, *args):
        sys.stderr.write('fake_odoo: ' + fmt % args + '\n')


class Authority(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        with lock:
            state['authority_posts'].append({'auth': self.headers.get('Authorization'), 'usin': body.get('usin')})
            save()
        data = json.dumps({'invoiceNumber': '4271839DIAB12CD34EF56', 'dated': '2026-12-07 12:00:00',
                           'validationResponse': {'statusCode': '00', 'status': 'Valid', 'error': ''}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        sys.stderr.write('fake_authority: ' + fmt % args + '\n')


save()
threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', AUTH_PORT), Authority).serve_forever, daemon=True).start()
ThreadingHTTPServer(('127.0.0.1', ODOO_PORT), Odoo).serve_forever()
