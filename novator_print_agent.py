#!/usr/bin/env python3
"""Novator Print Agent: prints jobs from Odoo Direct Print on local printers, is the
secure backup of the Odoo Pakistan Tax apps (FBR, PRA, SRB, KPRA, FBR Digital Invoicing), and
reads ZKTeco biometric devices for Biometric Attendance Pro (nv_biometric.py, [biometric] section).

Copyright Novator Technologies. Licensed to buyers of the Odoo apps "Direct Print"
(novator_direct_print), "Pakistan Tax Secure Backup" (novator_pk_tax_relay) and "Biometric
Attendance Pro" (novator_biometric_attendance_pro) under the Odoo Proprietary License v1.0.

Printing: the agent only makes outgoing HTTPS requests to your Odoo.
Secure backup: when your Odoo server cannot reach the tax authority, Odoo hands the sale to
the agent, which posts it to the authority from the shop's internet connection and reports
the answer to Odoo. The authority's token comes from Odoo with each job and stays in memory
for that one request: it is never written to disk or to the log. A local journal (no
credentials) makes sure a sale is never posted twice.

Usage:
    python3 novator_print_agent.py setup        # Direct Print: enter Odoo URL and token
    python3 novator_print_agent.py relay-setup  # Secure backup: enter Odoo URL and token
    python3 novator_print_agent.py              # run (same as "run")
    python3 novator_print_agent.py printers     # list the printers the agent can see
    python3 novator_print_agent.py once         # one print poll, then exit (for checks)
    python3 novator_print_agent.py relay-once   # one secure backup round, then exit
    python3 novator_print_agent.py biometric-test # connect to the biometric devices Odoo lists

Linux / macOS print through CUPS (lp). Windows prints through the Windows spooler
(needs: pip install pywin32 pypdfium2). Network label printers (ZPL over port 9100)
can be added in the [network_printers] section of the configuration file.
"""
import configparser
import http.client
import http.server
import http.cookiejar
import json
import logging
import logging.handlers
import os
import platform
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = '1.2.0'
IS_WINDOWS = sys.platform.startswith('win')
DEFAULT_POLL = 3
HELLO_EVERY = 300
MAX_BACKOFF = 60
NETWORK_PREFIX = 'net:'
RELAY_POLL = 20
RELAY_PORT = 8737

_logger = logging.getLogger('novator_print_agent')


# --------------------------------------------------------------------------- config
def default_config_path():
    if os.environ.get('NVP_AGENT_CONFIG'):
        return os.environ['NVP_AGENT_CONFIG']
    if IS_WINDOWS:
        base = os.environ.get('PROGRAMDATA') or os.path.expanduser('~')
        return os.path.join(base, 'Novator Print Agent', 'novator_print_agent.ini')
    if os.geteuid() == 0:
        return '/etc/novator_print_agent.ini'
    return os.path.join(os.path.expanduser('~'), '.config', 'novator_print_agent.ini')


class Config:
    def __init__(self, path):
        self.path = path
        self.parser = configparser.ConfigParser(interpolation=None)
        self.parser.optionxform = str  # keep printer names as typed
        self.parser.read(path, encoding='utf-8')
        if not self.parser.has_section('odoo'):
            self.parser.add_section('odoo')

    def get(self, key, default=''):
        return self.parser.get('odoo', key, fallback=default).strip()

    @property
    def url(self):
        return self.get('url').rstrip('/')

    @property
    def token(self):
        return self.get('token')

    @property
    def database(self):
        return self.get('database')

    @property
    def poll_seconds(self):
        try:
            return max(1, int(self.get('poll_seconds', str(DEFAULT_POLL))))
        except ValueError:
            return DEFAULT_POLL

    @property
    def verify_ssl(self):
        return self.get('verify_ssl', 'true').lower() not in ('0', 'false', 'no')

    @property
    def ca_file(self):
        return self.get('ca_file')

    def network_printers(self):
        """{name: (host, port)} from [network_printers], e.g. ``Zebra Dock = 192.168.1.50:9100``."""
        result = {}
        if self.parser.has_section('network_printers'):
            for name, value in self.parser.items('network_printers'):
                host, _, port = value.strip().partition(':')
                if host:
                    try:
                        result[name.strip()] = (host.strip(), int(port or 9100))
                    except ValueError:
                        _logger.warning('Ignoring network printer %s: bad port %r', name, port)
        return result

    def save(self, url, token, database=''):
        self.parser.set('odoo', 'url', url.rstrip('/'))
        self.parser.set('odoo', 'token', token)
        self.parser.set('odoo', 'database', database)
        if not self.parser.has_option('odoo', 'poll_seconds'):
            self.parser.set('odoo', 'poll_seconds', str(DEFAULT_POLL))
        if not self.parser.has_section('network_printers'):
            self.parser.add_section('network_printers')
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('# Novator Print Agent configuration\n')
            f.write('# [network_printers]: label printers reached directly on port 9100, e.g.\n')
            f.write('#   Zebra Dock = 192.168.1.50:9100\n')
            self.parser.write(f)
        if not IS_WINDOWS:
            os.chmod(self.path, 0o600)

    # Secure backup (Pakistan Tax) ------------------------------------------
    def relay(self):
        return RelaySettings(self)

    def save_relay(self, url, token, database='', port=RELAY_PORT):
        if not self.parser.has_section('relay'):
            self.parser.add_section('relay')
        self.parser.set('relay', 'url', url.rstrip('/'))
        self.parser.set('relay', 'token', token)
        self.parser.set('relay', 'database', database)
        self.parser.set('relay', 'port', str(port or RELAY_PORT))
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('# Novator Print Agent configuration\n')
            self.parser.write(f)
        if not IS_WINDOWS:
            os.chmod(self.path, 0o600)


class RelaySettings:
    """The [relay] section, shaped like the [odoo] one so OdooClient can use it."""

    def __init__(self, config):
        self.config = config
        self.path = config.path

    def get(self, key, default=''):
        return self.config.parser.get('relay', key, fallback=default).strip()

    url = property(lambda self: self.get('url').rstrip('/'))
    token = property(lambda self: self.get('token'))
    database = property(lambda self: self.get('database'))
    verify_ssl = property(lambda self: self.get('verify_ssl', 'true').lower() not in ('0', 'false', 'no'))
    ca_file = property(lambda self: self.get('ca_file'))

    @property
    def configured(self):
        return bool(self.url and self.token)

    @property
    def port(self):
        try:
            return int(self.get('port', str(RELAY_PORT)))
        except ValueError:
            return RELAY_PORT

    def allowed_origins(self):
        """Pages allowed to wake the agent: the Odoo URL, plus any listed in
        allowed_origins (for example a second domain of the same Odoo)."""
        origins = {_origin(self.url)}
        for extra in self.get('allowed_origins').split(','):
            if extra.strip():
                origins.add(_origin(extra.strip()))
        return {o for o in origins if o}


def _origin(url):
    parts = urllib.parse.urlsplit(url or '')
    if not parts.scheme or not parts.netloc:
        return ''
    return '%s://%s' % (parts.scheme.lower(), parts.netloc.lower())


# ------------------------------------------------------------------------- printers
class PrintError(Exception):
    pass


class CupsBackend:
    name = 'cups'

    def list_printers(self):
        if not shutil.which('lpstat'):
            return []
        default = ''
        try:
            out = subprocess.run(['lpstat', '-d'], capture_output=True, text=True, timeout=15).stdout
            if ':' in out:
                default = out.split(':', 1)[1].strip()
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            out = subprocess.run(['lpstat', '-e'], capture_output=True, text=True, timeout=15).stdout
        except (OSError, subprocess.SubprocessError) as e:
            _logger.warning('lpstat failed: %s', e)
            return []
        return [{'name': n.strip(), 'default': n.strip() == default} for n in out.splitlines() if n.strip()]

    def print_file(self, printer, path, kind, copies, title):
        if not shutil.which('lp'):
            raise PrintError('CUPS (lp) is not installed on this computer.')
        cmd = ['lp', '-d', printer, '-n', str(copies), '-t', title[:100]]
        if kind == 'raw':
            cmd += ['-o', 'raw']
        cmd.append(path)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise PrintError((proc.stderr or proc.stdout or 'lp failed').strip())
        return proc.stdout.strip()


class WindowsBackend:
    name = 'windows'

    def __init__(self):
        try:
            import win32print  # noqa: F401
        except ImportError:
            raise SystemExit('pywin32 is required on Windows: pip install pywin32 pypdfium2')

    def list_printers(self):
        import win32print
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        try:
            default = win32print.GetDefaultPrinter()
        except Exception:
            default = ''
        return [{'name': p[2], 'default': p[2] == default} for p in win32print.EnumPrinters(flags, None, 1)]

    def _raw(self, printer, data, copies, title):
        import win32print
        handle = win32print.OpenPrinter(printer)
        try:
            for _ in range(copies):
                win32print.StartDocPrinter(handle, 1, (title[:100], None, 'RAW'))
                try:
                    win32print.StartPagePrinter(handle)
                    win32print.WritePrinter(handle, data)
                    win32print.EndPagePrinter(handle)
                finally:
                    win32print.EndDocPrinter(handle)
        finally:
            win32print.ClosePrinter(handle)

    def _pdf(self, printer, path, copies, title):
        sumatra = self._sumatra()
        if sumatra:
            args = [sumatra, '-print-to', printer, '-print-settings', '%dx' % copies, '-silent', path]
            proc = subprocess.run(args, capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                raise PrintError('SumatraPDF failed (%s)' % proc.returncode)
            return
        try:
            import pypdfium2 as pdfium
            import win32con
            import win32ui
            from PIL import ImageWin
        except ImportError:
            raise PrintError('PDF printing on Windows needs pypdfium2 and Pillow (pip install pypdfium2 pillow).')
        pdf = pdfium.PdfDocument(path)
        dc = win32ui.CreateDC()
        dc.CreatePrinterDC(printer)
        try:
            dpi_x = dc.GetDeviceCaps(win32con.LOGPIXELSX)
            page_w = dc.GetDeviceCaps(win32con.PHYSICALWIDTH)
            page_h = dc.GetDeviceCaps(win32con.PHYSICALHEIGHT)
            off_x = dc.GetDeviceCaps(win32con.PHYSICALOFFSETX)
            off_y = dc.GetDeviceCaps(win32con.PHYSICALOFFSETY)
            for _ in range(copies):
                dc.StartDoc(title[:100])
                for page in pdf:
                    width_pt, height_pt = page.get_size()
                    scale = min(page_w / (width_pt / 72.0 * dpi_x), page_h / (height_pt / 72.0 * dpi_x))
                    bitmap = page.render(scale=dpi_x / 72.0).to_pil().convert('RGB')
                    w, h = int(bitmap.width * scale), int(bitmap.height * scale)
                    dc.StartPage()
                    ImageWin.Dib(bitmap).draw(dc.GetHandleOutput(), (-off_x, -off_y, w - off_x, h - off_y))
                    dc.EndPage()
                dc.EndDoc()
        finally:
            dc.DeleteDC()
            pdf.close()

    def _sumatra(self):
        here = os.path.dirname(os.path.abspath(sys.argv[0]))
        for candidate in (os.path.join(here, 'SumatraPDF.exe'), shutil.which('SumatraPDF.exe') or ''):
            if candidate and os.path.exists(candidate):
                return candidate
        return ''

    def print_file(self, printer, path, kind, copies, title):
        if kind == 'raw':
            with open(path, 'rb') as f:
                self._raw(printer, f.read(), copies, title)
        else:
            self._pdf(printer, path, copies, title)
        return 'ok'


def send_to_socket(host, port, data, copies, timeout=20):
    for _ in range(copies):
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(data)


# ---------------------------------------------------------------------------- client
class AuthError(Exception):
    pass


class OdooClient:
    def __init__(self, config):
        self.config = config
        context = ssl.create_default_context(cafile=config.ca_file or None)
        if not config.verify_ssl:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self.cookies))
        self.db_selected = False

    def _select_db(self):
        if self.config.database and not self.db_selected:
            url = '%s/web/login?db=%s' % (self.config.url, urllib.parse.quote(self.config.database))
            try:
                self.opener.open(urllib.request.Request(url, headers={'User-Agent': self._ua()}), timeout=30).read()
            except urllib.error.HTTPError:
                pass
            self.db_selected = True

    def _ua(self):
        return 'NovatorPrintAgent/%s (%s)' % (VERSION, platform.system())

    def request(self, path, payload=None, method='POST', raw=False, timeout=60):
        self._select_db()
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.config.url + path, data=data, method=method, headers={
            'Authorization': 'Bearer ' + self.config.token,
            'Content-Type': 'text/plain',  # not application/json: Odoo 13-15 would treat it as JSON-RPC
            'User-Agent': self._ua(),
        })
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise AuthError('Odoo refused the token (revoked or wrong). Run setup again.')
            raise
        return body if raw else json.loads(body.decode() or '{}')


# ----------------------------------------------------------------------------- agent
class Agent:
    def __init__(self, config):
        self.config = config
        self.client = OdooClient(config)
        self.backend = WindowsBackend() if IS_WINDOWS else CupsBackend()
        self.last_hello = 0
        self.poll_seconds = config.poll_seconds

    def printers(self):
        printers = self.backend.list_printers()
        for name in self.config.network_printers():
            printers.append({'name': NETWORK_PREFIX + name, 'default': False, 'raw': True})
        return printers

    def hello(self):
        printers = self.printers()
        res = self.client.request('/nvp/agent/hello', {
            'hostname': socket.gethostname(),
            'os': '%s %s' % (platform.system(), platform.release()),
            'version': VERSION,
            'backend': self.backend.name,
            'printers': printers,
        })
        self.poll_seconds = max(1, int(res.get('poll_seconds') or self.config.poll_seconds))
        self.last_hello = time.time()
        _logger.info('Connected to Odoo as agent "%s" (%s), %d printer(s)',
                     res.get('agent'), res.get('company'), len(printers))
        return res

    def print_job(self, job):
        job_id, printer, kind = job['id'], job['printer'], job.get('type', 'pdf')
        copies = max(1, min(int(job.get('copies') or 1), 50))
        title = job.get('title') or 'Odoo document'
        started = time.time()
        try:
            data = self.client.request('/nvp/agent/job/%d/content' % job_id, method='GET', raw=True, timeout=300)
            if not data:
                raise PrintError('Empty document')
            if printer.startswith(NETWORK_PREFIX):
                target = self.config.network_printers().get(printer[len(NETWORK_PREFIX):])
                if not target:
                    raise PrintError('Network printer %s is no longer in the agent configuration.' % printer)
                if kind != 'raw':
                    raise PrintError('Network printers on port 9100 accept ZPL only.')
                send_to_socket(target[0], target[1], data, copies)
            else:
                suffix = '.pdf' if kind == 'pdf' else '.zpl'
                fd, path = tempfile.mkstemp(prefix='nvp_', suffix=suffix)
                try:
                    with os.fdopen(fd, 'wb') as f:
                        f.write(data)
                    self.backend.print_file(printer, path, kind, copies, title)
                finally:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
        except (PrintError, OSError, subprocess.SubprocessError) as e:
            _logger.warning('Job %s "%s" on %s failed: %s', job_id, title, printer, e)
            self.client.request('/nvp/agent/job/%d/result' % job_id, {'ok': False, 'error': str(e)})
            return False
        _logger.info('Printed job %s "%s" on %s (%d cop%s, %d bytes) in %.1fs', job_id, title, printer, copies,
                     'y' if copies == 1 else 'ies', len(data), time.time() - started)
        self.client.request('/nvp/agent/job/%d/result' % job_id, {'ok': True})
        return True

    def poll_once(self):
        if time.time() - self.last_hello > HELLO_EVERY:
            self.hello()
        jobs = self.client.request('/nvp/agent/poll', {}).get('jobs') or []
        for job in jobs:
            self.print_job(job)
        return len(jobs)

    def run(self):
        backoff = 0
        while True:
            try:
                count = self.poll_once()
                backoff = 0
                if not count:
                    time.sleep(self.poll_seconds)
            except AuthError as e:
                _logger.error('%s', e)
                time.sleep(MAX_BACKOFF)
            except (urllib.error.URLError, OSError, ValueError) as e:
                backoff = min(MAX_BACKOFF, max(self.poll_seconds, backoff * 2 or 2))
                _logger.warning('Cannot reach Odoo (%s). Retrying in %ss.', e, backoff)
                self.last_hello = 0
                time.sleep(backoff)


# ------------------------------------------------------------- secure backup (relay)
class RelayJournal:
    """Local record of every request the agent sends to a tax authority.

    A row is written ("sending") before the request goes out and updated with the
    outcome after it. It holds no credentials: job number, a one-time job key, the
    sale number, the outcome and the authority's answer. Rows still "sending" after
    a crash are reported as "no answer" and never sent again.
    """

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS jobs (
            odoo TEXT, job INTEGER, nonce TEXT, usin TEXT, authority TEXT, state TEXT,
            status INTEGER, text TEXT, error TEXT, tls TEXT, created REAL, updated REAL,
            PRIMARY KEY (odoo, job, nonce))''')
        if not IS_WINDOWS:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def seen(self, odoo, job, nonce):
        with self.lock:
            return self.db.execute('SELECT state FROM jobs WHERE odoo=? AND job=? AND nonce=?',
                                   (odoo, job, nonce)).fetchone() is not None

    def start(self, odoo, job):
        now = time.time()
        with self.lock:
            self.db.execute('INSERT INTO jobs (odoo, job, nonce, usin, authority, state, created, updated) '
                            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            (odoo, job['job'], job['nonce'], job.get('usin') or '', job.get('authority') or '',
                             'sending', now, now))

    def finish(self, odoo, job, outcome):
        with self.lock:
            self.db.execute('UPDATE jobs SET state=?, status=?, text=?, error=?, tls=?, updated=? '
                            'WHERE odoo=? AND job=? AND nonce=?',
                            (outcome['outcome'], outcome.get('status'), outcome.get('text') or '',
                             outcome.get('error') or '', outcome.get('tls') or '', time.time(),
                             odoo, job['job'], job['nonce']))

    def mark_reported(self, odoo, job, nonce, note=''):
        with self.lock:
            self.db.execute("UPDATE jobs SET state='reported', error=CASE WHEN ?='' THEN error ELSE ? END, "
                            "updated=? WHERE odoo=? AND job=? AND nonce=?",
                            (note, note, time.time(), odoo, job, nonce))

    def recover(self):
        """After a crash or power cut: a request that was going out may have reached the authority."""
        with self.lock:
            cur = self.db.execute("UPDATE jobs SET state='no_answer', error='The agent stopped while sending', "
                                  "updated=? WHERE state='sending'", (time.time(),))
            return cur.rowcount

    def unreported(self, odoo):
        with self.lock:
            rows = self.db.execute("SELECT job, nonce, state, status, text, error, tls FROM jobs "
                                   "WHERE odoo=? AND state IN ('answered', 'no_answer', 'unsent') ORDER BY created",
                                   (odoo,)).fetchall()
        return [{'job': r[0], 'nonce': r[1], 'outcome': r[2], 'status': r[3], 'text': r[4], 'error': r[5],
                 'tls': r[6]} for r in rows]

    def cleanup(self, days=90):
        with self.lock:
            self.db.execute("DELETE FROM jobs WHERE state='reported' AND updated < ?", (time.time() - days * 86400,))


def _tls_context():
    """TLS 1.2 or 1.3 only, certificate and host name checks (PRAL notice on TLS 1.2)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def post_authority(job, connect_timeout=10):
    """One POST to the tax authority. Returns an outcome:
    answered (with status and text), unsent (the request certainly never left this
    computer: no connection or TLS handshake) or no_answer (it may have arrived)."""
    url = urllib.parse.urlsplit(job['url'])
    if url.scheme not in ('https', 'http'):
        return {'outcome': 'unsent', 'error': 'Unsupported address %s' % job['url']}
    host, port = url.hostname, url.port or (443 if url.scheme == 'https' else 80)
    path = url.path + ('?' + url.query if url.query else '')
    body = json.dumps(job.get('body')).encode()
    headers = dict(job.get('headers') or {})
    headers.setdefault('Content-Type', 'application/json')
    headers['Content-Length'] = str(len(body))
    if url.scheme == 'https':
        conn = http.client.HTTPSConnection(host, port, timeout=connect_timeout, context=_tls_context())
    else:  # stand-in servers in tests only
        conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
    try:
        conn.connect()  # TCP and the TLS handshake: nothing of the sale is sent yet
    except (OSError, ssl.SSLError) as e:
        conn.close()
        return {'outcome': 'unsent', 'error': 'Could not connect to the authority: %s' % e}
    tls = conn.sock.version() if hasattr(conn.sock, 'version') else 'none (test server)'
    try:
        conn.sock.settimeout(max(5, min(int(job.get('timeout') or 30), 120)))
        conn.request(job.get('method') or 'POST', path, body=body, headers=headers)
        response = conn.getresponse()
        text = response.read().decode('utf-8', 'replace')
        return {'outcome': 'answered', 'status': response.status, 'text': text[:200000], 'tls': tls}
    except (OSError, http.client.HTTPException) as e:
        return {'outcome': 'no_answer', 'error': 'No answer from the authority: %s' % e, 'tls': tls}
    finally:
        conn.close()
        # the job (with the authority's token) is dropped by the caller right after this


class Relay:
    """Secure backup worker: claims jobs from Odoo, posts them, reports the outcome."""

    def __init__(self, config):
        self.settings = config.relay()
        self.client = OdooClient(self.settings)
        self.odoo = self.settings.url
        self.journal = RelayJournal(os.path.join(os.path.dirname(os.path.abspath(config.path)),
                                                 'relay_journal.sqlite3'))
        self.work_lock = threading.Lock()  # one request to an authority at a time
        self.poll_seconds = RELAY_POLL
        self.last_hello = 0
        recovered = self.journal.recover()
        if recovered:
            _logger.warning('Secure backup: %d request(s) were interrupted last time; reported as "no answer", '
                            'never sent again.', recovered)

    def hello(self):
        res = self.client.request('/pk_tax_relay/v1/hello', {
            'hostname': socket.gethostname(), 'os': '%s %s' % (platform.system(), platform.release()),
            'version': VERSION})
        self.poll_seconds = max(5, int(res.get('poll_seconds') or RELAY_POLL))
        self.last_hello = time.time()
        _logger.info('Secure backup connected as "%s" (%s), %d journal(s)', res.get('agent'), res.get('company'),
                     len(res.get('journals') or []))
        return res

    def report(self, row):
        """Send one outcome to Odoo. False when Odoo cannot be reached (kept for later)."""
        body = {'job': row['job'], 'nonce': row['nonce'], 'outcome': row['outcome'], 'status': row.get('status'),
                'text': row.get('text') or '', 'error': row.get('error') or '', 'tls': row.get('tls') or ''}
        try:
            res = self.client.request('/pk_tax_relay/v1/result', body)
        except urllib.error.HTTPError as e:
            if e.code == 409:  # released in Odoo meanwhile: Odoo no longer expects this outcome
                self.journal.mark_reported(self.odoo, row['job'], row['nonce'], 'Odoo no longer expected it')
                return {}
            raise
        self.journal.mark_reported(self.odoo, row['job'], row['nonce'])
        return res

    def flush(self):
        for row in self.journal.unreported(self.odoo):
            self.report(row)

    def process(self, job):
        """Post one claimed job exactly once and report it. Returns Odoo's result."""
        with self.work_lock:
            if self.journal.seen(self.odoo, job['job'], job['nonce']):
                return {}
            self.journal.start(self.odoo, job)
            outcome = post_authority(job)
            self.journal.finish(self.odoo, job, outcome)
        _logger.info('Secure backup: %s %s -> %s%s', job.get('authority'), job.get('usin'), outcome['outcome'],
                     ' (HTTP %s)' % outcome.get('status') if outcome.get('status') else '')
        row = dict(outcome, job=job['job'], nonce=job['nonce'])
        try:
            return self.report(row)
        except (urllib.error.URLError, OSError, ValueError) as e:
            _logger.warning('Secure backup: outcome of %s kept, Odoo not reachable (%s)', job.get('usin'), e)
            return {'state': 'pending_report'}

    def wake(self, job_id):
        """Called from the till: take this job now."""
        jobs = self.client.request('/pk_tax_relay/v1/claim', {'job': int(job_id), 'limit': 1}).get('jobs') or []
        if not jobs:
            return {'state': 'not_waiting'}
        return self.process(jobs[0]) or {'state': 'done'}

    def run_once(self):
        if time.time() - self.last_hello > 300:
            self.hello()
        self.flush()
        jobs = self.client.request('/pk_tax_relay/v1/claim', {'limit': 5}).get('jobs') or []
        unsent = 0
        for job in jobs:
            res = self.process(job)
            unsent += 1 if res and res.get('relay') == 'queued' else 0
        self.journal.cleanup()
        return len(jobs), unsent

    def run(self):
        backoff = 0
        while True:
            try:
                count, unsent = self.run_once()
                # the shop cannot reach the authority either: wait longer before the next try
                backoff = min(300, max(self.poll_seconds, backoff * 2)) if unsent else 0
                time.sleep(backoff or (0 if count and not unsent else self.poll_seconds))
            except AuthError as e:
                _logger.error('Secure backup: %s', e)
                time.sleep(MAX_BACKOFF)
            except (urllib.error.URLError, OSError, ValueError) as e:
                backoff = min(MAX_BACKOFF, max(self.poll_seconds, backoff * 2 or 2))
                _logger.warning('Secure backup: cannot reach Odoo (%s). Retrying in %ss.', e, backoff)
                self.last_hello = 0
                time.sleep(backoff)

    # local wake-up listener ----------------------------------------------------
    def serve(self):
        relay = self
        allowed = self.settings.allowed_origins()
        port = self.settings.port
        hosts = {'127.0.0.1:%d' % port, 'localhost:%d' % port}

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = 'NovatorAgent/%s' % VERSION

            def _cors(self):
                origin = self.headers.get('Origin') or ''
                if origin and origin.lower() in allowed:
                    self.send_header('Access-Control-Allow-Origin', origin)
                    self.send_header('Vary', 'Origin')
                    self.send_header('Access-Control-Allow-Methods', 'POST, GET, OPTIONS')
                    self.send_header('Access-Control-Allow-Headers', 'Content-Type')
                    self.send_header('Access-Control-Allow-Private-Network', 'true')
                    self.send_header('Access-Control-Max-Age', '600')

            def _ok_request(self):
                # Only this computer, and only pages of your Odoo (no other web site can use the agent).
                if (self.headers.get('Host') or '').lower() not in hosts:
                    return False
                origin = (self.headers.get('Origin') or '').lower()
                return not origin or origin in allowed

            def _send(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self._cors()
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                if not self._ok_request():
                    return self._send(403, {'error': 'origin'})
                self.send_response(204)
                self._cors()
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                if not self._ok_request():
                    return self._send(403, {'error': 'origin'})
                if self.path == '/relay/status':
                    return self._send(200, {'agent': 'Novator Agent', 'version': VERSION, 'relay': True})
                self._send(404, {'error': 'not_found'})

            def do_POST(self):
                if not self._ok_request() or not (self.headers.get('Origin') or ''):
                    return self._send(403, {'error': 'origin'})
                if self.path != '/relay/wake':
                    return self._send(404, {'error': 'not_found'})
                try:
                    length = min(int(self.headers.get('Content-Length') or 0), 10000)
                    body = json.loads(self.rfile.read(length) or b'{}')
                    job_id = int(body.get('job'))
                except (ValueError, TypeError):
                    return self._send(400, {'error': 'job'})
                if body.get('db') and relay.settings.database and body['db'] != relay.settings.database:
                    return self._send(400, {'error': 'database'})
                try:
                    return self._send(200, relay.wake(job_id))
                except AuthError as e:
                    return self._send(502, {'error': str(e)})
                except (urllib.error.URLError, OSError, ValueError) as e:
                    return self._send(502, {'error': 'Odoo not reachable: %s' % e})

            def log_message(self, fmt, *args):
                _logger.debug('wake listener: ' + fmt, *args)

        server = http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
        server.daemon_threads = True
        _logger.info('Secure backup: listening for the till on 127.0.0.1:%d', port)
        threading.Thread(target=server.serve_forever, name='relay-wake', daemon=True).start()
        return server


# ------------------------------------------------------------------------------ main
def setup_logging(config_path):
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    logging.getLogger().setLevel(logging.INFO)
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        logging.getLogger().addHandler(console)
    try:
        log_path = os.path.join(os.path.dirname(os.path.abspath(config_path)), 'novator_print_agent.log')
        handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding='utf-8')
        handler.setFormatter(fmt)
        logging.getLogger().addHandler(handler)
    except OSError:
        pass


def cmd_setup(config):
    print('Novator Print Agent %s setup' % VERSION)
    url = input('Odoo URL [%s]: ' % config.url).strip() or config.url
    token = input('Agent token: ').strip() or config.token
    database = input('Database (leave empty if Odoo has one database) [%s]: ' % config.database).strip() \
        or config.database
    config.save(url, token, database)
    print('Saved %s' % config.path)
    try:
        Agent(Config(config.path)).hello()
        print('Connected. The agent and its printers now show in Odoo.')
    except Exception as e:  # noqa: BLE001
        print('Could not connect yet: %s' % e)


def cmd_relay_setup(config):
    relay = config.relay()
    print('Novator Agent %s: secure backup for the Pakistan Tax apps' % VERSION)
    print('In Odoo: Accounting > Pakistan Tax > Novator Agents > New > Connect Agent.')
    url = input('Odoo URL [%s]: ' % (relay.url or config.url)).strip() or relay.url or config.url
    token = input('Agent token (starts with nvr_): ').strip() or relay.token
    database = input('Database (leave empty if Odoo has one database) [%s]: ' % (relay.database or config.database)
                     ).strip() or relay.database or config.database
    config.save_relay(url, token, database, relay.port)
    print('Saved %s' % config.path)
    try:
        Relay(Config(config.path)).hello()
        print('Connected. The agent now shows in Odoo and reports sales when the server cannot.')
    except Exception as e:  # noqa: BLE001
        print('Could not connect yet: %s' % e)


def main(argv):
    command = argv[1] if len(argv) > 1 else 'run'
    path = default_config_path()
    if '--config' in argv:
        path = argv[argv.index('--config') + 1]
    config = Config(path)
    if command == 'setup':
        return cmd_setup(config)
    if command == 'relay-setup':
        return cmd_relay_setup(config)
    setup_logging(path)
    if command == 'version':
        print(VERSION)
        return
    import nv_biometric
    bio = nv_biometric.BiometricConfig(config.parser, path)
    if command == 'biometric-test':
        if not bio.enabled:
            raise SystemExit('No [biometric] section with a token in %s' % path)
        nv_biometric.BiometricWorker(bio, VERSION).test()
        return
    print_ready = bool(config.url and config.token)
    relay_ready = config.relay().configured
    if command == 'printers':
        for p in Agent(config).printers():
            print('%s%s' % (p['name'], ' (default)' if p.get('default') else ''))
        return
    if command == 'relay-once':
        if not relay_ready:
            raise SystemExit('Secure backup not configured. Run: %s relay-setup' % os.path.basename(argv[0]))
        relay = Relay(config)
        relay.hello()
        print('jobs: %d, not sent: %d' % relay.run_once())
        return
    if command == 'once':
        if not print_ready and not bio.enabled:
            raise SystemExit('Not configured. Run: %s setup' % os.path.basename(argv[0]))
        if print_ready:
            agent = Agent(config)
            agent.hello()
            agent.poll_once()
        if bio.enabled:
            nv_biometric.BiometricWorker(bio, VERSION).cycle()
        return
    if not print_ready and not relay_ready and not bio.enabled:
        raise SystemExit('Not configured. Run: %s setup (Direct Print) or %s relay-setup (secure backup), or add a '
                         '[biometric] section' % (os.path.basename(argv[0]), os.path.basename(argv[0])))
    _logger.info('Novator Print Agent %s starting (config %s)', VERSION, path)
    if bio.enabled:
        worker = nv_biometric.BiometricWorker(bio, VERSION)
        _logger.info('Biometric devices: on (%s)', bio.url)
        if not print_ready and not relay_ready:
            return worker.run()
        threading.Thread(target=worker.run, name='biometric', daemon=True).start()
    if relay_ready:
        relay = Relay(config)
        try:
            relay.serve()
        except OSError as e:
            _logger.error('Secure backup: cannot listen on 127.0.0.1:%d (%s); the till cannot wake the agent, '
                          'it still checks Odoo every %ss.', config.relay().port, e, RELAY_POLL)
        if not print_ready:
            return relay.run()
        threading.Thread(target=relay.run, name='relay', daemon=True).start()
    agent = Agent(config)
    _logger.info('Printing through %s', agent.backend.name)
    agent.run()


if __name__ == '__main__':
    main(sys.argv)
