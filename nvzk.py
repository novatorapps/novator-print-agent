# Copyright Novator Technologies. License: Odoo Proprietary License v1.0 (buyers of Biometric Attendance Pro).
"""Novator ZK client: reads ZKTeco standalone devices over TCP port 4370.

Written by Novator Technologies from ZKTeco's "Communication protocol manual" and public
protocol descriptions. It contains no third-party code. Standard library only, Python 3.6+,
so the same file runs inside Odoo (13.0 to 20.0) and in the Novator agent.
"""
import socket
import struct
from datetime import datetime

CMD_CONNECT = 1000
CMD_EXIT = 1001
CMD_ENABLEDEVICE = 1002
CMD_DISABLEDEVICE = 1003
CMD_RESTART = 1004
CMD_REFRESHDATA = 1013
CMD_GET_VERSION = 1100
CMD_AUTH = 1102
CMD_PREPARE_DATA = 1500
CMD_DATA = 1501
CMD_FREE_DATA = 1502
CMD_PREPARE_BUFFER = 1503
CMD_READ_BUFFER = 1504
CMD_ACK_OK = 2000
CMD_ACK_ERROR = 2001
CMD_ACK_DATA = 2002
CMD_ACK_UNAUTH = 2005
CMD_DB_RRQ = 7
CMD_USER_WRQ = 8
CMD_OPTIONS_RRQ = 11
CMD_ATTLOG_RRQ = 13
CMD_DELETE_USER = 18
CMD_GET_FREE_SIZES = 50
CMD_GET_TIME = 201
CMD_SET_TIME = 202

FCT_ATTLOG = 1
FCT_USER = 5

TCP_MAGIC = b'\x50\x50\x82\x7d'
MAX_CHUNK = 0xFFC0


class ZKError(Exception):
    pass


def checksum(buf):
    """16-bit one's complement sum of little-endian words, as the device expects."""
    total = 0
    length = len(buf)
    i = 0
    while i + 1 < length:
        total += buf[i] | (buf[i + 1] << 8)
        if total > 0xFFFF:
            total -= 0xFFFF
        i += 2
    if length % 2:
        total += buf[-1]
        if total > 0xFFFF:
            total -= 0xFFFF
    return (~total) & 0xFFFF


def make_packet(command, session, reply, data=b''):
    head = struct.pack('<4H', command, 0, session, reply)
    chk = checksum(head + data)
    return struct.pack('<4H', command, chk, session, reply) + data


def tcp_frame(packet):
    return TCP_MAGIC + struct.pack('<I', len(packet)) + packet


def encode_time(dt):
    return (((dt.year % 100) * 12 * 31 + (dt.month - 1) * 31 + dt.day - 1) * 86400
            + (dt.hour * 60 + dt.minute) * 60 + dt.second)


def decode_time(value):
    second = value % 60
    value //= 60
    minute = value % 60
    value //= 60
    hour = value % 24
    value //= 24
    day = value % 31 + 1
    value //= 31
    month = value % 12 + 1
    value //= 12
    year = value + 2000
    return datetime(year, month, day, hour, minute, second)


def comm_key(key, session_id, ticks=50):
    """Scrambled communication key sent with CMD_AUTH."""
    key = int(key or 0)
    k = 0
    for i in range(32):
        k = (k << 1) | 1 if key & (1 << i) else k << 1
    k = (k + session_id) & 0xFFFFFFFF
    b = bytearray(struct.pack('<I', k))
    b = bytearray([b[0] ^ ord('Z'), b[1] ^ ord('K'), b[2] ^ ord('S'), b[3] ^ ord('O')])
    lo, hi = struct.unpack('<HH', bytes(b))
    b = bytearray(struct.pack('<HH', hi, lo))
    t = ticks & 0xFF
    return bytes([b[0] ^ t, b[1] ^ t, t, b[3] ^ t])


def _cstr(raw):
    return raw.split(b'\x00', 1)[0].decode('utf-8', 'replace').strip()


def parse_attendance(data, count=None):
    """Attendance buffer (without the 4-byte size) -> list of dicts.

    The record size (40, 16 or 8 bytes) depends on the firmware: it is the buffer length divided
    by the number of records the device reports (CMD_GET_FREE_SIZES).
    """
    records = []
    if not data:
        return records
    size = None
    if count:
        guess = len(data) // count
        if guess in (40, 16, 8) and guess * count == len(data):
            size = guess
    if size is None:
        for size in (40, 16, 8):
            if len(data) % size == 0:
                break
        else:
            size = 40
    for off in range(0, len(data) - size + 1, size):
        chunk = data[off:off + size]
        if size == 40:
            uid, user_id, verify, ts, status = struct.unpack('<H24sB4sB', chunk[:32])
            pin = _cstr(user_id) or str(uid)
            work_code = ''
        elif size == 16:
            user_no, ts, verify, status, _res, work = struct.unpack('<I4sBB2sI', chunk)
            pin = str(user_no)
            work_code = str(work) if work else ''
        else:
            uid, verify, ts, status = struct.unpack('<HB4sB', chunk)
            pin = str(uid)
            work_code = ''
        try:
            when = decode_time(struct.unpack('<I', ts)[0])
        except ValueError:
            continue
        records.append({'pin': pin, 'local_time': when, 'status': status, 'verify': verify,
                        'work_code': work_code})
    return records


def parse_users(data):
    users = []
    if not data:
        return users
    size = 72 if len(data) % 72 == 0 else 28
    for off in range(0, len(data) - size + 1, size):
        chunk = data[off:off + size]
        if size == 72:
            uid, privilege, password, name, card, group, user_id = struct.unpack('<HB8s24sIx7sx24s', chunk)
            users.append({'uid': uid, 'pin': _cstr(user_id) or str(uid), 'name': _cstr(name),
                          'privilege': privilege, 'card': str(card) if card else '', 'group': _cstr(group)})
        else:
            uid, privilege, password, name, card, group, tz, user_no = struct.unpack('<HB5s8sIxBhI', chunk)
            users.append({'uid': uid, 'pin': str(user_no or uid), 'name': _cstr(name),
                          'privilege': privilege, 'card': str(card) if card else '', 'group': str(group)})
    return users


def pack_user72(uid, pin, name, privilege=0, password='', card=0, group='1'):
    return struct.pack('<HB8s24sIx7sx24s', int(uid), int(privilege or 0),
                       (password or '').encode()[:8], (name or '').encode('utf-8')[:24],
                       int(card or 0), str(group or '1').encode()[:7], str(pin).encode()[:24])


class ZKClient:
    """Minimal TCP client. Use as a context manager:

        with ZKClient('192.168.1.201', 4370, password=0) as zk:
            punches = zk.get_attendance()
    """

    def __init__(self, ip, port=4370, password=0, timeout=10):
        self.address = (ip, int(port or 4370))
        self.password = int(password or 0)
        self.timeout = timeout
        self.sock = None
        self.session = 0
        self.reply = 0xFFFF - 1
        self.last = None

    # ------------------------------------------------------------- transport
    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.disconnect()

    def _recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            part = self.sock.recv(n - len(buf))
            if not part:
                raise ZKError('connection closed by the device')
            buf += part
        return buf

    def _recv_packet(self):
        head = self._recv_exact(8)
        if head[:4] != TCP_MAGIC:
            raise ZKError('not a ZK device (bad header)')
        length = struct.unpack('<I', head[4:8])[0]
        if length < 8 or length > 16 * 1024 * 1024:
            raise ZKError('bad packet length %s' % length)
        packet = self._recv_exact(length)
        cmd, _chk, session, reply = struct.unpack('<4H', packet[:8])
        return cmd, session, reply, packet[8:]

    def _send(self, command, data=b''):
        self.reply = (self.reply + 1) % 0xFFFF
        self.sock.sendall(tcp_frame(make_packet(command, self.session, self.reply, data)))

    def command(self, command, data=b''):
        self._send(command, data)
        cmd, session, reply, payload = self._recv_packet()
        self.last = (cmd, payload)
        return cmd, payload

    def connect(self):
        self.sock = socket.create_connection(self.address, timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self.session = 0
        self.reply = 0xFFFF - 1
        self._send(CMD_CONNECT)
        cmd, session, reply, payload = self._recv_packet()
        self.session = session
        if cmd == CMD_ACK_UNAUTH:
            cmd, payload = self.command(CMD_AUTH, comm_key(self.password, self.session))
        if cmd != CMD_ACK_OK:
            raise ZKError('the device refused the connection (wrong communication key?)')
        return True

    def disconnect(self):
        if self.sock:
            try:
                self._send(CMD_EXIT)
            except OSError:
                pass
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _ok(self, command, data=b''):
        cmd, payload = self.command(command, data)
        if cmd not in (CMD_ACK_OK, CMD_ACK_DATA):
            raise ZKError('command %s refused (%s)' % (command, cmd))
        return payload

    # ------------------------------------------------------------- bulk read
    def _read_buffer(self, command, fct=0, ext=0):
        cmd, payload = self.command(CMD_PREPARE_BUFFER, struct.pack('<bhii', 1, command, fct, ext))
        if cmd == CMD_DATA:
            return payload
        if cmd != CMD_ACK_OK:
            raise ZKError('the device refused the data request (%s)' % cmd)
        size = struct.unpack('<I', payload[1:5])[0]
        data = b''
        start = 0
        while start < size:
            chunk = min(MAX_CHUNK, size - start)
            data += self._read_chunk(start, chunk)
            start += chunk
        try:
            self.command(CMD_FREE_DATA)
        except ZKError:
            pass
        return data

    def _read_chunk(self, start, size):
        cmd, payload = self.command(CMD_READ_BUFFER, struct.pack('<ii', start, size))
        if cmd == CMD_DATA:
            return payload
        if cmd != CMD_PREPARE_DATA:
            raise ZKError('unexpected reply %s while reading' % cmd)
        data = b''
        while True:
            cmd, _session, _reply, payload = self._recv_packet()
            if cmd == CMD_DATA:
                data += payload
            elif cmd == CMD_ACK_OK:
                break
            else:
                raise ZKError('unexpected reply %s while reading' % cmd)
        return data

    # ------------------------------------------------------------- operations
    def get_serial(self):
        payload = self._ok(CMD_OPTIONS_RRQ, b'~SerialNumber\x00')
        text = payload.split(b'\x00', 1)[0].decode('ascii', 'replace')
        return text.split('=', 1)[1] if '=' in text else text

    def get_firmware(self):
        return _cstr(self._ok(CMD_GET_VERSION))

    def get_sizes(self):
        payload = self._ok(CMD_GET_FREE_SIZES)
        if len(payload) < 80:
            return {}
        fields = struct.unpack('<20i', payload[:80])
        return {'user_count': fields[4], 'fp_count': fields[6], 'log_count': fields[8]}

    def get_time(self):
        return decode_time(struct.unpack('<I', self._ok(CMD_GET_TIME)[:4])[0])

    def set_time(self, local_dt):
        self._ok(CMD_SET_TIME, struct.pack('<I', encode_time(local_dt)))
        return True

    def get_attendance(self):
        try:
            count = self.get_sizes().get('log_count')
        except ZKError:
            count = None
        data = self._read_buffer(CMD_ATTLOG_RRQ, FCT_ATTLOG)
        return parse_attendance(data[4:] if len(data) >= 4 else b'', count)

    def get_users(self):
        data = self._read_buffer(CMD_USERTEMP_RRQ_USERS, FCT_USER)
        return parse_users(data[4:] if len(data) >= 4 else b'')

    def set_user(self, pin, name, privilege=0, card='', password='', uid=None, users=None):
        users = users if users is not None else self.get_users()
        existing = [u for u in users if u['pin'] == str(pin)]
        if uid is None:
            uid = existing[0]['uid'] if existing else (max([u['uid'] for u in users] or [0]) + 1)
        card_no = int(card) if str(card or '').isdigit() else 0
        self._ok(CMD_USER_WRQ, pack_user72(uid, pin, name, privilege, password, card_no))
        self.refresh()
        return uid

    def delete_user(self, pin, users=None):
        users = users if users is not None else self.get_users()
        found = [u for u in users if u['pin'] == str(pin)]
        if not found:
            return False
        self._ok(CMD_DELETE_USER, struct.pack('<H', found[0]['uid']))
        self.refresh()
        return True

    def refresh(self):
        try:
            self._ok(CMD_REFRESHDATA)
        except ZKError:
            pass

    def restart(self):
        self._send(CMD_RESTART)
        return True


CMD_USERTEMP_RRQ_USERS = 9


def run_operation(zk, op, args):
    """Runs one queued operation on a connected client. Returns a result dict."""
    args = args or {}
    if op == 'set_user':
        uid = zk.set_user(args['pin'], args.get('name', ''), args.get('privilege', 0), args.get('card', ''))
        return {'uid': uid}
    if op == 'delete_user':
        return {'deleted': zk.delete_user(args['pin'])}
    if op == 'set_time':
        local = datetime.strptime(args['local_time'], '%Y-%m-%d %H:%M:%S')
        zk.set_time(local)
        return {'time': args['local_time']}
    if op == 'read_users':
        return {'users': zk.get_users()}
    if op == 'info':
        info = {'serial': zk.get_serial(), 'firmware': zk.get_firmware()}
        info.update(zk.get_sizes())
        return info
    if op == 'restart':
        return {'restarted': zk.restart()}
    if op == 'read_attendance':
        return {'punches': zk.get_attendance()}
    raise ZKError('unknown operation %s' % op)
