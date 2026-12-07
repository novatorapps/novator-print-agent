# Copyright Novator Technologies. License OPL-1.
"""A ZKTeco standalone device simulator on TCP (port 4370 by default), for tests and demos.

    python3 fake_zk.py --port 4370 --serial FAKEZK0001 --users 5 --punches 200 [--key 1234]
"""
import argparse
import random
import socket
import socketserver
import struct
import threading
from datetime import datetime, timedelta

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import nvzk  # noqa: E402


class FakeDevice:
    def __init__(self, serial='FAKEZK0001', key=0, record_size=40):
        self.serial = serial
        self.key = int(key or 0)
        self.record_size = record_size
        self.users = []          # dicts uid, pin, name, privilege, card
        self.punches = []        # dicts pin, local_time, status, verify
        self.clock_offset = timedelta(0)
        self.lock = threading.Lock()
        self.restarted = 0

    def seed(self, users=5, days=3, start=None):
        start = start or (datetime.now() - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        for i in range(1, users + 1):
            self.users.append({'uid': i, 'pin': str(100 + i), 'name': 'User %s' % i, 'privilege': 0, 'card': ''})
        for d in range(days):
            day = start + timedelta(days=d)
            for u in self.users:
                self.punches.append({'pin': u['pin'], 'local_time': day.replace(hour=9, minute=random.randint(0, 20)),
                                     'status': 0, 'verify': 1})
                self.punches.append({'pin': u['pin'], 'local_time': day.replace(hour=17, minute=random.randint(30, 59)),
                                     'status': 1, 'verify': 1})

    def att_buffer(self):
        out = b''
        for p in self.punches:
            uid = next((u['uid'] for u in self.users if u['pin'] == p['pin']), 0)
            ts = struct.pack('<I', nvzk.encode_time(p['local_time']))
            if self.record_size == 40:
                out += struct.pack('<H24sB4sB8s', uid, p['pin'].encode(), p['verify'], ts, p['status'], b'')
            elif self.record_size == 16:
                out += struct.pack('<I4sBB2sI', int(p['pin']), ts, p['verify'], p['status'], b'', 0)
            else:
                out += struct.pack('<HB4sB', int(p['pin']), p['verify'], ts, p['status'])
        return struct.pack('<I', len(out)) + out

    def user_buffer(self):
        out = b''.join(nvzk.pack_user72(u['uid'], u['pin'], u['name'], u['privilege'], '',
                                        int(u['card']) if str(u['card']).isdigit() else 0) for u in self.users)
        return struct.pack('<I', len(out)) + out


class Handler(socketserver.BaseRequestHandler):
    def _recv(self, n):
        buf = b''
        while len(buf) < n:
            part = self.request.recv(n - len(buf))
            if not part:
                raise ConnectionError
            buf += part
        return buf

    def _send(self, cmd, reply, data=b''):
        self.request.sendall(nvzk.tcp_frame(nvzk.make_packet(cmd, self.session, reply, data)))

    def handle(self):
        dev = self.server.device
        self.session = random.randint(1, 60000)
        authed = not dev.key
        pending = b''
        try:
            while True:
                head = self._recv(8)
                if head[:4] != nvzk.TCP_MAGIC:
                    return
                packet = self._recv(struct.unpack('<I', head[4:8])[0])
                cmd, chk, session, reply = struct.unpack('<4H', packet[:8])
                data = packet[8:]
                if nvzk.checksum(struct.pack('<4H', cmd, 0, session, reply) + data) != chk:
                    self._send(nvzk.CMD_ACK_ERROR, reply)
                    continue
                if cmd == nvzk.CMD_CONNECT:
                    self._send(nvzk.CMD_ACK_OK if authed else nvzk.CMD_ACK_UNAUTH, reply)
                    continue
                if cmd == nvzk.CMD_AUTH:
                    expected = nvzk.comm_key(dev.key, self.session)
                    authed = data[:2] == expected[:2] and data[3:4] == expected[3:4]
                    self._send(nvzk.CMD_ACK_OK if authed else nvzk.CMD_ACK_UNAUTH, reply)
                    continue
                if not authed:
                    self._send(nvzk.CMD_ACK_UNAUTH, reply)
                    continue
                if cmd == nvzk.CMD_EXIT:
                    self._send(nvzk.CMD_ACK_OK, reply)
                    return
                with dev.lock:
                    if cmd == nvzk.CMD_PREPARE_BUFFER:
                        _one, command, fct, ext = struct.unpack('<bhii', data[:11])
                        pending = dev.att_buffer() if command == nvzk.CMD_ATTLOG_RRQ else dev.user_buffer()
                        if len(pending) < 200:
                            self._send(nvzk.CMD_DATA, reply, pending)
                        else:
                            self._send(nvzk.CMD_ACK_OK, reply, b'\x00' + struct.pack('<I', len(pending)) + b'\x00' * 4)
                    elif cmd == nvzk.CMD_READ_BUFFER:
                        start, size = struct.unpack('<ii', data[:8])
                        chunk = pending[start:start + size]
                        self._send(nvzk.CMD_PREPARE_DATA, reply, struct.pack('<I', len(chunk)))
                        for i in range(0, len(chunk), 1024):
                            self._send(nvzk.CMD_DATA, reply, chunk[i:i + 1024])
                        self._send(nvzk.CMD_ACK_OK, reply)
                    elif cmd == nvzk.CMD_FREE_DATA:
                        pending = b''
                        self._send(nvzk.CMD_ACK_OK, reply)
                    elif cmd == nvzk.CMD_USER_WRQ:
                        u = nvzk.parse_users(data[:72])[0]
                        dev.users = [x for x in dev.users if x['uid'] != u['uid'] and x['pin'] != u['pin']]
                        dev.users.append(u)
                        self._send(nvzk.CMD_ACK_OK, reply)
                    elif cmd == nvzk.CMD_DELETE_USER:
                        uid = struct.unpack('<H', data[:2])[0]
                        dev.users = [x for x in dev.users if x['uid'] != uid]
                        self._send(nvzk.CMD_ACK_OK, reply)
                    elif cmd == nvzk.CMD_GET_TIME:
                        now = datetime.now().replace(microsecond=0) + dev.clock_offset
                        self._send(nvzk.CMD_ACK_OK, reply, struct.pack('<I', nvzk.encode_time(now)))
                    elif cmd == nvzk.CMD_SET_TIME:
                        target = nvzk.decode_time(struct.unpack('<I', data[:4])[0])
                        dev.clock_offset = target - datetime.now().replace(microsecond=0)
                        self._send(nvzk.CMD_ACK_OK, reply)
                    elif cmd == nvzk.CMD_OPTIONS_RRQ:
                        key = data.split(b'\x00', 1)[0]
                        value = dev.serial if key == b'~SerialNumber' else ''
                        self._send(nvzk.CMD_ACK_OK, reply, key + b'=' + value.encode() + b'\x00')
                    elif cmd == nvzk.CMD_GET_VERSION:
                        self._send(nvzk.CMD_ACK_OK, reply, b'Ver 6.60 Fake\x00')
                    elif cmd == nvzk.CMD_GET_FREE_SIZES:
                        fields = [0] * 20
                        fields[4], fields[6], fields[8] = len(dev.users), len(dev.users) * 2, len(dev.punches)
                        self._send(nvzk.CMD_ACK_OK, reply, struct.pack('<20i', *fields))
                    elif cmd == nvzk.CMD_RESTART:
                        dev.restarted += 1
                        self._send(nvzk.CMD_ACK_OK, reply)
                        return
                    else:
                        self._send(nvzk.CMD_ACK_OK, reply)
        except (ConnectionError, OSError):
            return


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start(device, host='127.0.0.1', port=0):
    server = Server((host, port), Handler)
    server.device = device
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=4370)
    ap.add_argument('--serial', default='FAKEZK0001')
    ap.add_argument('--key', type=int, default=0)
    ap.add_argument('--users', type=int, default=5)
    ap.add_argument('--days', type=int, default=3)
    args = ap.parse_args()
    dev = FakeDevice(args.serial, args.key)
    dev.seed(args.users, args.days)
    server = start(dev, args.host, args.port)
    print('fake ZK device %s on %s:%s (%s users, %s punches)' % (args.serial, args.host, server.server_address[1],
                                                                  len(dev.users), len(dev.punches)))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == '__main__':
    main()
