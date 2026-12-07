"""Biometric section of the Novator agent: reads ZKTeco devices on the local network (TCP 4370)
for the Odoo app "Biometric Attendance Pro" (novator_biometric_attendance_pro) and sends the
punches to Odoo over HTTPS. Only outgoing requests: no port forwarding.

Copyright Novator Technologies. Licensed to buyers of Biometric Attendance Pro under the
Odoo Proprietary License v1.0.

Configuration (same .ini file as the print agent):

    [biometric]
    url = https://erp.example.com
    token = nvba_...
    database =            ; only when the server has several databases
    poll_seconds = 20     ; how often Odoo is asked for devices and commands

Unsent punches are kept in a small SQLite journal next to the configuration file, so nothing is
lost when Odoo or the Internet is down: they are sent once Odoo answers again.
"""
import json
import logging
import os
import socket
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar
from datetime import datetime

import nvzk

_logger = logging.getLogger('novator_agent.biometric')
BATCH = 2000


class BiometricConfig:
    def __init__(self, parser, config_path):
        self.parser = parser
        self.path = config_path

    def get(self, key, default=''):
        value = self.parser.get('biometric', key, fallback='').strip() if self.parser.has_section('biometric') else ''
        if not value and key in ('url', 'database') and self.parser.has_section('odoo'):
            value = self.parser.get('odoo', key, fallback='').strip()
        return value or default

    @property
    def enabled(self):
        return self.parser.has_section('biometric') and bool(self.get('token'))

    @property
    def url(self):
        return self.get('url').rstrip('/')

    @property
    def journal(self):
        return os.path.join(os.path.dirname(os.path.abspath(self.path)), 'novator_biometric_journal.sqlite')


class Journal:
    """Batches waiting to be sent, and the last punch time read from each device."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('CREATE TABLE IF NOT EXISTS batch (id INTEGER PRIMARY KEY, device_id INTEGER, payload TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS state (device_id INTEGER PRIMARY KEY, last_punch TEXT)')
        self.db.commit()

    def add(self, device_id, payload):
        self.db.execute('INSERT INTO batch (device_id, payload) VALUES (?, ?)', (device_id, json.dumps(payload)))
        self.db.commit()

    def pending(self):
        return [(r[0], r[1], json.loads(r[2])) for r in self.db.execute('SELECT id, device_id, payload FROM batch ORDER BY id')]

    def done(self, batch_id):
        self.db.execute('DELETE FROM batch WHERE id = ?', (batch_id,))
        self.db.commit()

    def last_punch(self, device_id):
        row = self.db.execute('SELECT last_punch FROM state WHERE device_id = ?', (device_id,)).fetchone()
        return row[0] if row else ''

    def set_last_punch(self, device_id, value):
        self.db.execute('INSERT OR REPLACE INTO state (device_id, last_punch) VALUES (?, ?)', (device_id, value))
        self.db.commit()


class Client:
    def __init__(self, config, version):
        self.config = config
        self.version = version
        context = ssl.create_default_context()
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context),
                                                  urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.db_selected = False

    def post(self, path, payload, timeout=120):
        if self.config.get('database') and not self.db_selected:
            try:
                self.opener.open('%s/web/login?db=%s' % (self.config.url, urllib.parse.quote(self.config.get('database'))),
                                 timeout=30).read()
            except urllib.error.HTTPError:
                pass
            self.db_selected = True
        req = urllib.request.Request(self.config.url + path, data=json.dumps(payload).encode(), method='POST', headers={
            'Authorization': 'Bearer ' + self.config.get('token'),
            'Content-Type': 'text/plain',  # not application/json: Odoo 13-15 would treat it as JSON-RPC
            'User-Agent': 'NovatorAgent/%s biometric' % self.version,
        })
        with self.opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or '{}')


class BiometricWorker:
    def __init__(self, config, version):
        self.config = config
        self.client = Client(config, version)
        self.version = version
        self.journal = Journal(config.journal)
        self.last_pull = {}
        self.poll_seconds = max(5, int(config.get('poll_seconds', '20') or 20))

    def flush(self):
        """Send the batches of the journal, oldest first. Stops at the first failure."""
        for batch_id, device_id, payload in self.journal.pending():
            self.client.post('/novator/biometric/agent/push', payload)
            self.journal.done(batch_id)

    def pull_device(self, dev, commands):
        results, punches, info, error = [], [], {}, ''
        try:
            with nvzk.ZKClient(dev['ip'], dev.get('port') or 4370, dev.get('comm_key') or 0, timeout=20) as zk:
                info = {'serial': zk.get_serial(), 'firmware': zk.get_firmware()}
                info.update(zk.get_sizes())
                last = self.journal.last_punch(dev['id'])
                for p in zk.get_attendance():
                    stamp = p['local_time'].strftime('%Y-%m-%d %H:%M:%S')
                    if stamp > last:
                        punches.append({'pin': p['pin'], 'local_time': stamp, 'status': p['status'],
                                        'verify': p['verify'], 'work_code': p['work_code']})
                for cmd in commands:
                    try:
                        data = nvzk.run_operation(zk, cmd['op'], cmd.get('args') or {})
                        results.append({'id': cmd['id'], 'ok': True, 'message': 'OK', 'data': _jsonable(data)})
                    except (nvzk.ZKError, OSError, KeyError, ValueError) as err:
                        results.append({'id': cmd['id'], 'ok': False, 'message': str(err)})
        except (nvzk.ZKError, OSError) as err:
            error = '%s:%s: %s' % (dev['ip'], dev.get('port') or 4370, err)
            _logger.warning('Device %s: %s', dev['name'], error)
            for cmd in commands:
                results.append({'id': cmd['id'], 'ok': False, 'message': error})
        # journal first, then send: a crash or a network error never loses punches
        punches.sort(key=lambda p: p['local_time'])
        chunks = [punches[i:i + BATCH] for i in range(0, len(punches), BATCH)] or [[]]
        for idx, chunk in enumerate(chunks):
            payload = {'device_id': dev['id'], 'punches': chunk}
            if idx == 0:
                payload.update({'info': info, 'results': results, 'error': error})
            self.journal.add(dev['id'], payload)
        if punches:
            self.journal.set_last_punch(dev['id'], punches[-1]['local_time'])
        _logger.info('Device %s: %d new punch(es), %d command(s)%s', dev['name'], len(punches), len(results),
                     ' - ' + error if error else '')

    def cycle(self):
        self.flush()
        res = self.client.post('/novator/biometric/agent/poll', {'version': self.version,
                                                                 'hostname': socket.gethostname()})
        commands = {}
        for cmd in res.get('commands') or []:
            commands.setdefault(cmd['device_id'], []).append(cmd)
        now = time.time()
        for dev in res.get('devices') or []:
            due = now - self.last_pull.get(dev['id'], 0) >= int(dev.get('interval') or 300)
            if due or dev.get('pull_now') or commands.get(dev['id']):
                self.pull_device(dev, commands.get(dev['id'], []))
                self.last_pull[dev['id']] = now
        self.flush()
        return res

    def run(self):
        backoff = 0
        while True:
            try:
                self.cycle()
                backoff = 0
                time.sleep(self.poll_seconds)
            except urllib.error.HTTPError as err:
                if err.code == 401:
                    _logger.error('Odoo refused the biometric token (revoked or wrong).')
                    time.sleep(60)
                else:
                    backoff = min(300, max(10, backoff * 2 or 10))
                    _logger.warning('Odoo answered %s. Retrying in %ss.', err.code, backoff)
                    time.sleep(backoff)
            except (urllib.error.URLError, OSError, ValueError) as err:
                backoff = min(300, max(10, backoff * 2 or 10))
                _logger.warning('Cannot reach Odoo (%s). Punches stay in the journal. Retrying in %ss.', err, backoff)
                time.sleep(backoff)

    def test(self):
        """biometric-test: ask Odoo for the devices, connect to each one and print what it says."""
        res = self.client.post('/novator/biometric/agent/poll', {'version': self.version,
                                                                 'hostname': socket.gethostname()})
        devices = res.get('devices') or []
        print('Connected to Odoo: %d device(s) for this agent.' % len(devices))
        for dev in devices:
            try:
                with nvzk.ZKClient(dev['ip'], dev.get('port') or 4370, dev.get('comm_key') or 0, timeout=10) as zk:
                    sizes = zk.get_sizes()
                    print('  %s (%s): serial %s, %s users, %s logs, clock %s' % (
                        dev['name'], dev['ip'], zk.get_serial(), sizes.get('user_count'), sizes.get('log_count'),
                        zk.get_time()))
            except (nvzk.ZKError, OSError) as err:
                print('  %s (%s): NOT reachable: %s' % (dev['name'], dev['ip'], err))


def _jsonable(data):
    if isinstance(data, dict):
        return {k: _jsonable(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_jsonable(v) for v in data]
    if isinstance(data, datetime):
        return data.strftime('%Y-%m-%d %H:%M:%S')
    return data
