"""Secure backup check: runs the agent against tests/fake_relay.py.

usage: python check_relay.py <agent command> <workdir> <odoo port> <wake port>
<agent command> is the script (novator_print_agent.py) or the built exe.
Exit code 0 when every check passes.
"""
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

AGENT, WORK, ODOO_PORT, WAKE_PORT = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
TOKEN, SECRET = 'nvr_citoken_0123456789abcdef', 'auth-secret-token'
OUT = os.path.join(WORK, 'out')
CONF = os.path.join(WORK, 'agent.ini')
ORIGIN = 'http://127.0.0.1:%d' % ODOO_PORT
os.makedirs(WORK, exist_ok=True)
with open(CONF, 'w') as f:
    f.write('[relay]\nurl = %s\ntoken = %s\ndatabase = ci\nport = %d\n' % (ORIGIN, TOKEN, WAKE_PORT))
cmd = ([sys.executable, AGENT] if AGENT.endswith('.py') else [AGENT])

# a request that was going out when the computer lost power last time
db = sqlite3.connect(os.path.join(WORK, 'relay_journal.sqlite3'))
db.execute('''CREATE TABLE IF NOT EXISTS jobs (odoo TEXT, job INTEGER, nonce TEXT, usin TEXT, authority TEXT,
    state TEXT, status INTEGER, text TEXT, error TEXT, tls TEXT, created REAL, updated REAL,
    PRIMARY KEY (odoo, job, nonce))''')
db.execute("INSERT OR REPLACE INTO jobs VALUES (?, 99, 'key-99', 'INV/2026/00019', 'fbr_di', 'sending', NULL, '', '', "
           "'', ?, ?)", (ORIGIN, time.time(), time.time()))
db.commit()
db.close()

checks = []


def check(name, ok):
    checks.append((name, bool(ok)))
    print('PASS' if ok else 'FAIL', name)


def results():
    return json.load(open(os.path.join(OUT, 'results.json')))


for _ in range(2):  # second round: Odoo hands the first job out again with the same key
    subprocess.run(cmd + ['relay-once', '--config', CONF], timeout=120)
r = results()
by_job = {(x['job'], x['nonce']): x for x in r['results']}
check('hello sent with the version', (r['hello'] or {}).get('version'))
check('interrupted request reported as no answer, not sent', by_job.get((99, 'key-99'), {}).get('outcome') == 'no_answer')
check('job 1 answered by the authority', by_job.get((1, 'key-1'), {}).get('outcome') == 'answered'
      and '4271839DI' in by_job[(1, 'key-1')].get('text', ''))
check('job 2 unreachable reported as unsent', by_job.get((2, 'key-2'), {}).get('outcome') == 'unsent')
check('authority token sent to the authority', any(p['auth'] == 'Bearer ' + SECRET for p in r['authority_posts']))
check('job 1 posted once although handed out twice',
      len([p for p in r['authority_posts'] if p['usin'] == 'INV/2026/00021']) == 1)

# the till wakes the agent
proc = subprocess.Popen(cmd + ['run', '--config', CONF])
try:
    base = 'http://127.0.0.1:%d' % WAKE_PORT
    for _ in range(40):
        try:
            urllib.request.urlopen(urllib.request.Request(base + '/relay/status'), timeout=2).read()
            break
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)

    def post(origin, job=42):
        headers = {'Content-Type': 'application/json'}
        if origin:
            headers['Origin'] = origin
        req = urllib.request.Request(base + '/relay/wake', data=json.dumps({'job': job, 'db': 'ci'}).encode(),
                                     headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b'{}'), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, {}, e.headers

    pre = urllib.request.Request(base + '/relay/wake', method='OPTIONS', headers={
        'Origin': ORIGIN, 'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Private-Network': 'true'})
    with urllib.request.urlopen(pre, timeout=10) as resp:
        check('preflight allows the Odoo page on the private network',
              resp.headers.get('Access-Control-Allow-Private-Network') == 'true'
              and resp.headers.get('Access-Control-Allow-Origin') == ORIGIN)
    code, _, _ = post('https://evil.example.com')
    check('another web site cannot use the agent', code == 403)
    code, _, _ = post(None)
    check('a request without an origin is refused', code == 403)
    code, data, headers = post(ORIGIN)
    check('the till wakes the agent and gets the number', code == 200 and data.get('number') == 'DI123'
          and headers.get('Access-Control-Allow-Origin') == ORIGIN)
    r = results()
    check('the woken job was claimed by its number', 42 in r['wake_claims'])
    check('the woken job was posted once', len([p for p in r['authority_posts'] if p['usin'] == 'POS/0042']) == 1)
finally:
    proc.terminate()
    proc.wait(timeout=20)

stored = b''
for name in os.listdir(WORK):
    path = os.path.join(WORK, name)
    if os.path.isfile(path):
        stored += open(path, 'rb').read()
check('the authority token is never written to disk', SECRET.encode() not in stored)
ok = all(v for _, v in checks)
print('RESULT', 'PASS' if ok else 'FAIL')
sys.exit(0 if ok else 1)
