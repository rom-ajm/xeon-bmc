"""Tests for agent/xeon_locks.py. Standard library only:  python3 -m unittest -v"""

import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_locks as xl  # noqa: E402


class Locks(unittest.TestCase):
    def test_host_check(self):
        hosts = xl.LOCAL_HOSTS | {"xeon.example.ts.net"}
        self.assertTrue(xl.host_allowed("xeon.example.ts.net:8768", hosts))
        self.assertTrue(xl.host_allowed("Xeon.Example.ts.net.", hosts))
        self.assertTrue(xl.host_allowed("127.0.0.1:8768", hosts))
        self.assertTrue(xl.host_allowed("[::1]:8768", hosts))
        self.assertFalse(xl.host_allowed("evil.example:8768", hosts))
        self.assertFalse(xl.host_allowed("xeon.example.ts.net:abc", hosts))
        self.assertFalse(xl.host_allowed(None, hosts))

    def test_normalize_origin(self):
        self.assertEqual(xl.normalize_origin("HTTPS://Xeon.Example:8444/"), "https://xeon.example:8444")
        for bad in ("", None, "null", "file:///x", "https://xeon.example/path", "wss://xeon.example"):
            self.assertEqual(xl.normalize_origin(bad), "")

    def test_peer_uid_is_none_for_tcp(self):
        s = socket.socket()
        try:
            self.assertIsNone(xl.peer_uid(s))
        finally:
            s.close()


class UnixSocket(unittest.TestCase):
    def test_socket_is_private_and_reports_the_peer(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(xl.peer_uid(self.connection))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sock")
            server = xl.unix_server(path, Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                c = socket.socket(socket.AF_UNIX)
                c.connect(path)
                c.sendall(b"GET / HTTP/1.0\r\n\r\n")
                self.assertIn(b"204", c.recv(100))
                c.close()
                self.assertEqual(seen, [os.getuid()])
            finally:
                server.shutdown()
                server.server_close()

    def test_stale_socket_replaced_other_files_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sock")
            s = socket.socket(socket.AF_UNIX)
            s.bind(path)
            s.close()  # a crash leaves the socket file behind
            xl.unix_server(path, BaseHTTPRequestHandler).server_close()
            plain = os.path.join(tmp, "plain")
            open(plain, "w").close()
            with self.assertRaises(OSError):
                xl.unix_server(plain, BaseHTTPRequestHandler)


if __name__ == "__main__":
    unittest.main()
