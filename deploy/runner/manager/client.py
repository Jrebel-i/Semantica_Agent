#!/usr/bin/env python3
"""Mounted as kubectl only in the API container."""

import json
import socket
import sys

args = sys.argv[1:]
body = json.load(sys.stdin) if args[4:] == ["create", "-f", "-"] else None
with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
    sock.settimeout(620)
    sock.connect("/run/session/manager.sock")
    socket.send_fds(sock, [json.dumps([args, body]).encode()], [0, 1])
    sys.exit(0 if sock.recv(1) == b"1" else 1)
