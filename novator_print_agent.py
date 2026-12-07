#!/usr/bin/env python3
"""Novator Print Agent: prints jobs from Odoo Direct Print on local printers, and (since 1.1.0)
reads ZKTeco biometric devices for Biometric Attendance Pro (see nv_biometric.py, [biometric] section).

Copyright Novator Technologies. Licensed to buyers of the Odoo app "Direct Print"
(novator_direct_print) under the Odoo Proprietary License v1.0.

The agent only makes outgoing HTTPS requests to your Odoo. Nothing is sent anywhere else.

Usage:
    python3 novator_print_agent.py setup      # enter Odoo URL and token
    python3 novator_print_agent.py            # run (same as "run")
    python3 novator_print_agent.py printers   # list the printers the agent can see
    python3 novator_print_agent.py once       # one poll, then exit (for checks)
    python3 novator_print_agent.py biometric-test   # connect to the biometric devices Odoo lists

Linux / macOS print through CUPS (lp). Windows prints through the Windows spooler
(needs: pip install pywin32 pypdfium2). Network label printers (ZPL over port 9100)
can be added in the [network_printers] section of the configuration file.
"""
import configparser
import http.cookiejar
import json
import logging
import logging.handlers
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import threading
import urllib.request

VERSION = '1.1.0'
IS_WINDOWS = sys.platform.startswith('win')
DEFAULT_POLL = 3
HELLO_EVERY = 300
MAX_BACKOFF = 60
NETWORK_PREFIX = 'net:'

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


def main(argv):
    command = argv[1] if len(argv) > 1 else 'run'
    path = default_config_path()
    if '--config' in argv:
        path = argv[argv.index('--config') + 1]
    config = Config(path)
    if command == 'setup':
        return cmd_setup(config)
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
    agent = Agent(config)
    if command == 'printers':
        for p in agent.printers():
            print('%s%s' % (p['name'], ' (default)' if p.get('default') else ''))
        return
    printing = bool(config.url and config.token)
    if not printing and not bio.enabled:
        raise SystemExit('Not configured. Run: %s setup' % os.path.basename(argv[0]))
    if command == 'once':
        if printing:
            agent.hello()
            agent.poll_once()
        if bio.enabled:
            nv_biometric.BiometricWorker(bio, VERSION).cycle()
        return
    if bio.enabled:
        worker = nv_biometric.BiometricWorker(bio, VERSION)
        _logger.info('Biometric devices: on (%s)', bio.url)
        if not printing:
            _logger.info('Novator Agent %s starting (biometric only, config %s)', VERSION, path)
            worker.run()
            return
        threading.Thread(target=worker.run, name='biometric', daemon=True).start()
    _logger.info('Novator Print Agent %s starting (%s, config %s)', VERSION, agent.backend.name, path)
    agent.run()


if __name__ == '__main__':
    main(sys.argv)
