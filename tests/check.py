"""usage: python check.py <outdir> <laser output> <zebra output>"""
import json
import os
import sys
import time

out, laser, zebra = sys.argv[1:4]
ok = True
for _ in range(60):
    if os.path.exists(os.path.join(out, 'results.json')):
        r = json.load(open(os.path.join(out, 'results.json')))
        if len(r['results']) == 2:
            break
    time.sleep(1)
r = json.load(open(os.path.join(out, 'results.json')))
names = [p['name'] for p in (r['hello'] or {}).get('printers', [])]
print('printers reported:', names)
print('results:', r['results'])
ok &= 'Test Laser' in names and 'Test Zebra' in names
ok &= all(v.get('ok') for v in r['results'].values()) and len(r['results']) == 2
for _ in range(30):
    if os.path.exists(laser) and os.path.getsize(laser) > 500 and os.path.exists(zebra):
        break
    time.sleep(1)
lp = open(laser, 'rb').read() if os.path.exists(laser) else b''
zp = open(zebra, 'rb').read() if os.path.exists(zebra) else b''
print('laser output: %d bytes, starts %r' % (len(lp), lp[:8]))
print('zebra output: %d bytes, %r' % (len(zp), zp[:60]))
ok &= lp.startswith(b'%PDF') and b'^XA' in zp
print('RESULT', 'PASS' if ok else 'FAIL')
sys.exit(0 if ok else 1)
