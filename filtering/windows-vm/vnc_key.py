#!/usr/bin/env python3
"""Minimal RFB (VNC) client: connect to the guest VNC server and send
keystrokes (default Return x2, space x1). No auth server assumed.
Usage: vnc_key.py [host] [port] [keysym,...]
"""
import socket
import struct
import sys
import time

host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
port = int(sys.argv[2]) if len(sys.argv) > 2 else 5902
keys = [int(x, 0) for x in sys.argv[3].split(",")] if len(sys.argv) > 3 else [0xFF0D, 0xFF0D, 0x20]

s = socket.create_connection((host, port), timeout=10)
ver = s.recv(12)
print("server version:", ver)
s.sendall(b"RFB 003.008\n")
n = s.recv(1)[0]
types = list(s.recv(n))
print("security types:", types)
if 1 not in types:
    raise SystemExit("server does not offer None security")
s.sendall(bytes([1]))
result = struct.unpack(">I", s.recv(4))[0]
print("security result:", result)
if result != 0:
    raise SystemExit("security failed")
s.sendall(bytes([1]))  # ClientInit: shared session
init = s.recv(24)
w, h = struct.unpack(">HH", init[:4])
namelen = struct.unpack(">I", init[20:24])[0]
name = s.recv(namelen)
print(f"desktop {name!r} {w}x{h}")
for ks in keys:
    for down in (1, 0):
        s.sendall(struct.pack(">BBHI", 4, down, 0, ks))
        time.sleep(0.12)
    time.sleep(0.6)
s.close()
print("keys sent:", [hex(k) for k in keys])
