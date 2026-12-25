#!/usr/bin/env python3
"""Locks shared by the xeon's services that tailscaled publishes (xeon_admin.py): Host
allowlist, exact Origin, the uid of the peer on a Unix socket, and a private socket.
Python 3.8+ standard library only.
"""

import os
import socket
import socketserver
import stat
import struct
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def host_allowed(host_header, allowed):
    """Accept only local or explicitly allowed Host names (DNS rebinding)."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    port = ""
    if h.startswith("["):  # "[::1]:8767"
        h, _, rest = h[1:].partition("]")
        if rest and not rest.startswith(":"):
            return False
        port = rest[1:]
    elif h.count(":") == 1:  # "name:8767"
        h, port = h.split(":", 1)
    if port and not port.isdigit():
        return False
    return h.rstrip(".") in allowed


def normalize_origin(origin):
    """'HTTPS://Name:8443/' -> 'https://name:8443'; '' when it isn't an http(s) origin."""
    o = urlsplit((origin or "").strip().lower())
    if o.scheme not in ("http", "https") or not o.netloc or o.path not in ("", "/"):
        return ""
    return f"{o.scheme}://{o.netloc}"


def peer_uid(sock):
    """uid of the process that connected to this Unix socket, as the kernel recorded it
    at connect time. None for TCP sockets, which can't tell."""
    if sock.family != socket.AF_UNIX:
        return None
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                          struct.calcsize("3i")))
    return uid


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def unix_server(path, handler):
    """Listen on a Unix socket only rom (and root) can open. A stale socket left by a
    crash is replaced; any other kind of file at that path is an error."""
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)
    except FileNotFoundError:
        pass
    old = os.umask(0o177)  # the socket is created 0600
    try:
        return UnixHTTPServer(path, handler)
    finally:
        os.umask(old)
