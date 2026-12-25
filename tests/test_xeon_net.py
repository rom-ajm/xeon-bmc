"""Tests for agent/xeon_net.py (network checks). Standard library only."""

import os
import socket
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_net as xn  # noqa: E402

ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eno1np0\t00000000\t0189A8C0\t0003\t0\t0\t200\t00000000\t0\t0\t0
eno1np0\t0089A8C0\t00000000\t0001\t0\t0\t200\t00FFFFFF\t0\t0\t0
wlan0\t00000000\t0100A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
"""


def reply(tid, rcode, ips, name="example.com"):
    """A DNS reply with a compressed name pointer in each answer, as servers send."""
    q = xn.build_query(tid, name)[12:]
    head = struct.pack(">HHHHHH", tid, 0x8180 | rcode, 1, len(ips), 0, 0)
    ans = b"".join(b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(ip) for ip in ips)
    return head + q + ans


class FakeUDP:
    """Answers each query from a {name: (rcode, ips)} table."""
    def __init__(self, table, server="192.168.137.1"):
        self.table, self.server, self.pending = table, server, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def settimeout(self, t):
        pass

    def sendto(self, data, addr):
        tid = struct.unpack(">H", data[:2])[0]
        labels, i = [], 12
        while data[i]:
            labels.append(data[i + 1:i + 1 + data[i]].decode())
            i += data[i] + 1
        name = ".".join(labels)
        if name not in self.table:
            raise socket.timeout("timed out")
        self.pending.append(reply(tid, *self.table[name], name=name))

    def recvfrom(self, n):
        return self.pending.pop(0), (self.server, 53)


class FakeICMP:
    """Echoes every request after `delay` fake seconds; drops the sequence numbers in `lose`."""
    def __init__(self, clock, delay=0.002, lose=()):
        self.clock, self.delay, self.lose, self.queue = clock, delay, set(lose), []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def settimeout(self, t):
        self.timeout = t

    def sendto(self, data, addr):
        seq = struct.unpack(">H", data[6:8])[0]
        if seq not in self.lose:
            self.queue.append(b"\x00\x00\x00\x00\x00\x07" + data[6:8] + data[8:])

    def recv(self, n):
        if not self.queue:
            self.clock.t += self.timeout
            raise socket.timeout("timed out")
        self.clock.t += self.delay
        return self.queue.pop(0)


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class RouteTest(unittest.TestCase):
    def test_lowest_metric_default(self):
        self.assertEqual(xn.default_route(ROUTE), ("eno1np0", "192.168.137.1"))

    def test_no_default(self):
        self.assertEqual(xn.default_route(ROUTE.splitlines()[0]), (None, None))
        self.assertEqual(xn.default_route(""), (None, None))


class DnsTest(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(xn.parse_response(reply(7, 0, ["1.2.3.4", "5.6.7.8"]), 7), (0, ["1.2.3.4", "5.6.7.8"]))

    def test_wrong_id_and_truncation_raise(self):
        with self.assertRaises(ValueError):
            xn.parse_response(reply(7, 0, ["1.2.3.4"]), 8)
        with self.assertRaises(ValueError):
            xn.parse_response(reply(7, 0, ["1.2.3.4"])[:-2], 7)
        with self.assertRaises(ValueError):
            xn.parse_response(b"\x00\x07", 7)

    def test_query_is_not_a_reply(self):
        with self.assertRaises(ValueError):
            xn.parse_response(xn.build_query(7, "example.com"), 7)

    def test_blocked(self):
        self.assertTrue(xn.is_blocked({"rcode": 0, "ips": ["0.0.0.0"]}))
        self.assertTrue(xn.is_blocked({"rcode": 3, "ips": []}))
        self.assertTrue(xn.is_blocked({"rcode": 5, "ips": []}))
        self.assertTrue(xn.is_blocked({"rcode": 0, "ips": []}))
        self.assertFalse(xn.is_blocked({"rcode": 0, "ips": ["142.250.1.1"]}))
        self.assertFalse(xn.is_blocked({"rcode": 0, "ips": ["0.0.0.0", "142.250.1.1"]}))

    def test_check_with_blocker(self):
        table = {"example.com": (0, ["104.20.23.154"]), "doubleclick.net": (0, ["0.0.0.0"]),
                 "pagead2.googlesyndication.com": (3, [])}
        res = xn.dns_check("192.168.137.1", "Router", lambda s, n: xn.lookup(s, n, sock_factory=lambda: FakeUDP(table)))
        self.assertEqual((res["ok"], res["adblock"], res["error"]), (True, True, None))
        self.assertIsNotNone(res["ms"])

    def test_check_without_blocker(self):
        table = {"example.com": (0, ["104.20.23.154"]), "doubleclick.net": (0, ["142.250.1.1"]),
                 "pagead2.googlesyndication.com": (0, ["0.0.0.0"])}
        res = xn.dns_check("192.168.137.1", "Router", lambda s, n: xn.lookup(s, n, sock_factory=lambda: FakeUDP(table)))
        self.assertEqual((res["ok"], res["adblock"]), (True, False))

    def test_check_dead_server(self):
        res = xn.dns_check("192.168.137.1", "Router", lambda s, n: xn.lookup(s, n, sock_factory=lambda: FakeUDP({})))
        self.assertEqual((res["ok"], res["adblock"], res["error"]), (False, None, "no answer"))

    def test_reply_from_another_address_is_ignored(self):
        sock = FakeUDP({"example.com": (0, ["1.1.1.1"])}, server="10.9.9.9")
        sock.recvfrom = lambda n, q=sock: (q.pending.pop(0), ("10.9.9.9", 53)) if q.pending else (_ for _ in ()).throw(socket.timeout())
        with self.assertRaises(socket.timeout):
            xn.lookup("192.168.137.1", "example.com", sock_factory=lambda: sock)


class PingTest(unittest.TestCase):
    def test_all_answer(self):
        clock = Clock()
        res = xn.ping("192.168.137.1", gap=0, sock_factory=lambda: FakeICMP(clock), clock=clock)
        self.assertEqual(res["loss_pct"], 0.0)
        self.assertAlmostEqual(res["rtt_ms"], 2.0, places=1)
        self.assertEqual(res["jitter_ms"], 0.0)

    def test_some_lost(self):
        clock = Clock()
        res = xn.ping("1.1.1.1", gap=0, sock_factory=lambda: FakeICMP(clock, lose={2}), clock=clock)
        self.assertEqual(res["loss_pct"], 25.0)
        self.assertIsNotNone(res["rtt_ms"])

    def test_none_answer(self):
        clock = Clock()
        res = xn.ping("1.1.1.1", gap=0, sock_factory=lambda: FakeICMP(clock, lose={1, 2, 3, 4}), clock=clock)
        self.assertEqual((res["rtt_ms"], res["jitter_ms"], res["loss_pct"]), (None, None, 100.0))


class LinkTest(unittest.TestCase):
    def test_reads_counters(self):
        with tempfile.TemporaryDirectory() as root:
            base = os.path.join(root, "class/net/eno1np0")
            os.makedirs(os.path.join(base, "statistics"))
            for rel, v in (("speed", "1000"), ("duplex", "full"), ("carrier_changes", "4"),
                           ("statistics/rx_errors", "0"), ("statistics/tx_errors", "2"),
                           ("statistics/rx_dropped", "9"), ("statistics/tx_dropped", "x")):
                with open(os.path.join(base, rel), "w") as f:
                    f.write(v + "\n")
            got = xn.link("eno1np0", root)
            self.assertEqual(got["speed_mbps"], 1000)
            self.assertEqual(got["duplex"], "full")
            self.assertEqual((got["tx_errors"], got["rx_dropped"], got["tx_dropped"]), (2, 9, None))
            self.assertIsNone(xn.link("../x", root))
            self.assertIsNone(xn.link(None, root))


class TailscaleTest(unittest.TestCase):
    def test_summary(self):
        st = {"BackendState": "Running", "Self": {"DNSName": "xeon.tail1.ts.net.", "HostName": "xeon"},
              "Peer": {"a": {"DNSName": "rom-slate7.tail1.ts.net.", "OS": "linux", "Online": True, "CurAddr": "192.168.0.20:41641"},
                       "b": {"HostName": "phone", "OS": "iOS", "Online": True, "CurAddr": ""},
                       "c": {"DNSName": "old.tail1.ts.net.", "OS": "linux", "Online": False, "CurAddr": "1.2.3.4:1"},
                       "d": "junk"}}
        got = xn.tailscale_summary(st)
        self.assertEqual((got["state"], got["name"], got["online"], got["peers"]), ("Running", "xeon", 2, 3))
        self.assertEqual([(d["name"], d["online"], d["direct"]) for d in got["devices"]],
                         [("phone", True, False), ("rom-slate7", True, True), ("old", False, False)])

    def test_garbage(self):
        got = xn.tailscale_summary({"Peer": None, "Self": "x"})
        self.assertEqual((got["state"], got["name"], got["peers"]), (None, None, 0))


class CheckerTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.root.name, "net"))
        with open(os.path.join(self.root.name, "net/route"), "w") as f:
            f.write(ROUTE)

    def tearDown(self):
        self.root.cleanup()

    def checker(self, ping_fn, ts_state="Running"):
        dns_calls = []

        def dns(server, label):
            dns_calls.append(server)
            return {"server": server, "label": label, "ok": True, "ms": 1.0, "adblock": True, "error": None}
        c = xn.NetChecker(30, ping_fn=ping_fn, dns_fn=dns, ts_fn=lambda: {"BackendState": ts_state, "Peer": {}},
                          proc_root=self.root.name, sys_root=self.root.name)
        return c, dns_calls

    def test_healthy(self):
        pinged = []

        def ping(host):
            pinged.append(host)
            return {"host": host, "rtt_ms": 1.0, "jitter_ms": 0.1, "loss_pct": 0.0}
        c, dns_calls = self.checker(ping)
        self.assertIsNone(c.latest())
        out = c.run_once()
        self.assertEqual(pinged, ["192.168.137.1", "1.1.1.1"])  # the second internet host only when needed
        self.assertEqual(dns_calls, ["192.168.137.1", xn.TS_DNS])
        self.assertEqual((out["iface"], out["internet"]["host"]), ("eno1np0", "1.1.1.1"))
        self.assertIs(c.latest(), out)

    def test_internet_down_tries_both_and_tailscale_off_skips_its_dns(self):
        def ping(host):
            return {"host": host, "rtt_ms": 0.5 if host.startswith("192.") else None, "jitter_ms": None,
                    "loss_pct": 0.0 if host.startswith("192.") else 100.0}
        c, dns_calls = self.checker(ping, ts_state="Stopped")
        out = c.run_once()
        self.assertEqual(out["internet"]["host"], "9.9.9.9")
        self.assertIsNone(out["internet"]["rtt_ms"])
        self.assertEqual(dns_calls, ["192.168.137.1"])

    def test_dns_runs_every_ten_minutes_unless_something_failed(self):
        c, calls = self.checker(lambda h: None)
        c._dns("192.168.137.1", True, now=0)
        c._dns("192.168.137.1", True, now=30)
        self.assertEqual(len(calls), 2)  # router + Tailscale, once
        c._dns("192.168.137.1", True, now=xn.DNS_EVERY + 1)
        self.assertEqual(len(calls), 4)
        c._dns("192.168.137.1", False, now=xn.DNS_EVERY + 2)  # Tailscale went away: check again now
        self.assertEqual(len(calls), 5)
        c.dns_fn = lambda server, label: calls.append(server) or {"server": server, "label": label, "ok": False,
                                                                   "ms": None, "adblock": None, "error": "no answer"}
        c._dns("192.168.137.1", False, now=2 * xn.DNS_EVERY + 5)  # the next round finds the failure
        c._dns("192.168.137.1", False, now=2 * xn.DNS_EVERY + 35)  # failing: every run until it's back
        self.assertEqual(len(calls), 7)

    def test_link_drops_over_the_last_day(self):
        c, _ = self.checker(lambda h: None)
        lk = lambda cc, iface="eno1np0": {"iface": iface, "carrier_changes": cc}
        first = lk(140)
        c._count_drops(first, now=0)
        self.assertEqual((first["drops_24h"], first["window_s"]), (0, 0))  # 70 drops before the agent started don't count
        later = lk(144)
        c._count_drops(later, now=3600)
        self.assertEqual((later["drops_24h"], later["window_s"]), (2, 3600))
        next_day = lk(144)
        c._count_drops(next_day, now=3600 + xn.DROP_WINDOW)
        self.assertEqual(next_day["drops_24h"], 0)  # the drops at hour 1 left the window
        other = lk(5, "wlan0")
        c._count_drops(other, now=3700 + xn.DROP_WINDOW)
        self.assertEqual(other["drops_24h"], 0)  # a different interface starts over

    def test_a_crashing_check_does_not_stop_the_rest(self):
        def ping(host):
            raise RuntimeError("boom")
        c, _ = self.checker(ping)
        c.ts_fn = lambda: (_ for _ in ()).throw(OSError("no socket"))
        out = c.run_once()
        self.assertIsNone(out["gateway"])
        self.assertIsNone(out["internet"])
        self.assertIsNone(out["tailscale"])
        self.assertEqual(len(out["dns"]), 1)


if __name__ == "__main__":
    unittest.main()
