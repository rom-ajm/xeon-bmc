"""Network health for the host agent: does the router answer, does the internet answer,
does DNS work and does it block ads, and how is Tailscale doing.

Read-only and needs no login anywhere: a few pings, a few DNS lookups, the link counters in
/sys and Tailscale's own status. It can't see the router's pages (clients, WAN, AdGuard
stats); those need the router's admin login.
"""

import json
import os
import random
import socket
import struct
import threading
import time
from collections import deque

PROC = "/proc"
SYS = "/sys"
TS_SOCK = "/run/tailscale/tailscaled.sock"
TS_DNS = "100.100.100.100"  # Tailscale's resolver: what the phones use when away from home
INTERNET = ("1.1.1.1", "9.9.9.9")  # the second is tried only if the first doesn't answer
TEST_NAME = "example.com"
AD_NAMES = ("doubleclick.net", "pagead2.googlesyndication.com")  # on every common blocklist
BLOCK_IPS = frozenset({"0.0.0.0", "127.0.0.1"})
PINGS = 4
PING_GAP = 0.2  # seconds between pings
PING_TIMEOUT = 1.0
DNS_TIMEOUT = 2.0
MAX_DEVICES = 30
MAX_TS_BYTES = 4 << 20
LINK_COUNTERS = ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped")
DNS_EVERY = 600  # DNS lookups go through the router's AdGuard and show in its stats: not every 30 s
DROP_WINDOW = 86400  # link drops are counted over the last day (since boot says little after a month)


def log(msg):
    print(f"xeon_net: {msg}", flush=True)


def read(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


# --------------------------------------------------------------------------
# Default route
# --------------------------------------------------------------------------
def default_route(text):
    """/proc/net/route -> (iface, gateway IP) of the default route with the lowest metric."""
    best = None
    for line in (text or "").splitlines()[1:]:
        p = line.split()
        if len(p) < 7 or p[1] != "00000000":
            continue
        try:
            flags, metric = int(p[3], 16), int(p[6])
            gw = socket.inet_ntoa(struct.pack("<I", int(p[2], 16)))
        except (ValueError, struct.error):
            continue
        if flags & 0x1 and flags & 0x2 and (best is None or metric < best[0]):  # RTF_UP, RTF_GATEWAY
            best = (metric, p[0], gw)
    return (best[1], best[2]) if best else (None, None)


# --------------------------------------------------------------------------
# Ping (unprivileged ICMP socket; net.ipv4.ping_group_range must include the group)
# --------------------------------------------------------------------------
def icmp_socket():
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)


def echo_request(seq):
    # The kernel fills in the identifier and checksum on a ping socket.
    return struct.pack(">BBHHH", 8, 0, 0, 0, seq) + b"xeon-net"


def ping(host, count=PINGS, gap=PING_GAP, timeout=PING_TIMEOUT, sock_factory=icmp_socket, clock=time.monotonic):
    """{"host", "rtt_ms", "jitter_ms", "loss_pct"}; rtt_ms is None when nothing came back."""
    rtts = []
    with sock_factory() as s:
        for seq in range(1, count + 1):
            if seq > 1:
                time.sleep(gap)
            sent = clock()
            try:
                s.sendto(echo_request(seq), (host, 0))
            except OSError:
                continue  # no route: counts as lost
            deadline = sent + timeout
            while True:
                left = deadline - clock()
                if left <= 0:
                    break
                s.settimeout(left)
                try:
                    data = s.recv(1024)
                except (socket.timeout, OSError):
                    break
                if len(data) >= 8 and data[0] == 0 and struct.unpack(">H", data[6:8])[0] == seq:
                    rtts.append((clock() - sent) * 1000.0)
                    break
    avg = sum(rtts) / len(rtts) if rtts else None
    jitter = (sum(abs(a - b) for a, b in zip(rtts, rtts[1:])) / (len(rtts) - 1)) if len(rtts) > 1 else None
    return {"host": host, "rtt_ms": None if avg is None else round(avg, 2),
            "jitter_ms": None if jitter is None else round(jitter, 2),
            "loss_pct": round(100.0 * (count - len(rtts)) / count, 1)}


# --------------------------------------------------------------------------
# DNS (one A query over UDP, parsed here so no resolver library is needed)
# --------------------------------------------------------------------------
def build_query(tid, name):
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.strip(".").split("."))
    return struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + labels + b"\0" + struct.pack(">HH", 1, 1)


def _skip_name(data, i):
    while True:
        if i >= len(data):
            raise ValueError("truncated name")
        n = data[i]
        if n & 0xC0 == 0xC0:
            return i + 2
        if n == 0:
            return i + 1
        i += n + 1


def parse_response(data, tid):
    """-> (rcode, [IPv4 addresses in the answer])"""
    if len(data) < 12:
        raise ValueError("short reply")
    rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
    if rid != tid or not flags & 0x8000:
        raise ValueError("not our reply")
    i = 12
    for _ in range(qd):
        i = _skip_name(data, i) + 4
    ips = []
    for _ in range(an):
        i = _skip_name(data, i)
        if i + 10 > len(data):
            raise ValueError("truncated answer")
        rtype, _cls, _ttl, rlen = struct.unpack(">HHIH", data[i:i + 10])
        i += 10
        if i + rlen > len(data):
            raise ValueError("truncated answer")
        if rtype == 1 and rlen == 4:
            ips.append(socket.inet_ntoa(data[i:i + 4]))
        i += rlen
    return flags & 0xF, ips


def udp_socket():
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def lookup(server, name, timeout=DNS_TIMEOUT, sock_factory=udp_socket, clock=time.monotonic):
    """{"rcode", "ips", "ms"}; raises OSError/ValueError when no usable reply came."""
    tid = random.randint(0, 0xFFFF)
    with sock_factory() as s:
        s.settimeout(timeout)
        start = clock()
        s.sendto(build_query(tid, name), (server, 53))
        while True:
            data, addr = s.recvfrom(4096)
            if addr[0] != server:
                continue
            try:
                rcode, ips = parse_response(data, tid)
            except ValueError:
                if clock() - start > timeout:
                    raise
                continue
            return {"rcode": rcode, "ips": ips, "ms": round((clock() - start) * 1000.0, 1)}


def is_blocked(res):
    """NXDOMAIN, REFUSED, an empty answer or 0.0.0.0: how blockers like AdGuard answer."""
    return res["rcode"] in (3, 5) or not res["ips"] or all(ip in BLOCK_IPS for ip in res["ips"])


def dns_check(server, label, lookup_fn=lookup):
    out = {"server": server, "label": label, "ok": False, "ms": None, "adblock": None, "error": None}
    try:
        res = lookup_fn(server, TEST_NAME)
        out["ms"] = res["ms"]
        out["ok"] = res["rcode"] == 0 and not is_blocked(res)
        if not out["ok"]:
            out["error"] = f"{TEST_NAME} did not resolve"
    except (OSError, ValueError) as e:
        out["error"] = "no answer" if isinstance(e, socket.timeout) else type(e).__name__
        return out
    verdicts = []
    for name in AD_NAMES:
        try:
            verdicts.append(is_blocked(lookup_fn(server, name)))
        except (OSError, ValueError):
            pass
    if verdicts:
        out["adblock"] = all(verdicts)
    return out


# --------------------------------------------------------------------------
# Link counters
# --------------------------------------------------------------------------
def link(iface, sys_root=SYS):
    if not iface or "/" in iface or iface.startswith("."):
        return None
    base = os.path.join(sys_root, "class/net", iface)

    def num(rel):
        try:
            v = int(read(os.path.join(base, rel)).strip())
            return v if v >= 0 else None  # speed reads -1 when the link is down
        except ValueError:
            return None
    out = {"iface": iface, "speed_mbps": num("speed"), "duplex": read(os.path.join(base, "duplex")).strip() or None,
           "carrier_changes": num("carrier_changes")}
    out.update({k: num("statistics/" + k) for k in LINK_COUNTERS})
    return out


# --------------------------------------------------------------------------
# Tailscale (its local API over the Unix socket; status is readable by any user)
# --------------------------------------------------------------------------
def tailscale_raw(path=TS_SOCK, timeout=3.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(b"GET /localapi/v0/status HTTP/1.0\r\nHost: local-tailscaled.sock\r\n\r\n")
        chunks, size = [], 0
        while size <= MAX_TS_BYTES:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
            size += len(b)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0]
    if status.split()[1:2] != [b"200"]:
        raise ValueError("tailscaled answered " + status.decode("ascii", "replace")[:60])
    return json.loads(body.decode("utf-8", "replace"))


def _name(node):
    dns = node.get("DNSName")
    name = dns.split(".", 1)[0] if isinstance(dns, str) and dns else node.get("HostName")
    return str(name or "?")[:63]


def tailscale_summary(st):
    peers = st.get("Peer") if isinstance(st.get("Peer"), dict) else {}
    devices = []
    for p in peers.values():
        if not isinstance(p, dict):
            continue
        online = bool(p.get("Online"))
        devices.append({"name": _name(p), "os": str(p.get("OS") or "")[:20], "online": online,
                        "direct": bool(online and p.get("CurAddr"))})
    devices.sort(key=lambda d: (not d["online"], d["name"]))
    me = st.get("Self") if isinstance(st.get("Self"), dict) else {}
    return {"state": str(st.get("BackendState") or "")[:30] or None, "name": _name(me) if me else None,
            "online": sum(d["online"] for d in devices), "peers": len(devices), "devices": devices[:MAX_DEVICES]}


# --------------------------------------------------------------------------
# The checker: runs every interval on its own thread, the sampler reads latest()
# --------------------------------------------------------------------------
class NetChecker:
    def __init__(self, interval=30.0, ping_fn=ping, dns_fn=dns_check, ts_fn=tailscale_raw, proc_root=PROC, sys_root=SYS):
        self.interval = interval
        self.ping_fn, self.dns_fn, self.ts_fn = ping_fn, dns_fn, ts_fn
        self.proc_root, self.sys_root = proc_root, sys_root
        self.lock = threading.Lock()
        self.result = None
        self.carrier = deque()  # (monotonic time, iface, carrier_changes) over DROP_WINDOW
        self.dns_at, self.dns_key, self.dns = None, None, []  # last DNS round: when, for which servers

    def latest(self):
        with self.lock:
            return self.result

    def _try(self, label, fn, default=None):
        try:
            return fn()
        except Exception as e:  # one broken check must not stop the others
            log(f"{label} failed: {e!r}")
            return default

    def run_once(self):
        iface, gw = default_route(read(os.path.join(self.proc_root, "net/route")))
        out = {"checked_at": round(time.time(), 1), "interval_s": self.interval, "iface": iface,
               "gateway": None, "internet": None, "dns": [], "link": None, "tailscale": None}
        if gw:
            out["gateway"] = self._try("gateway ping", lambda: self.ping_fn(gw))
        for host in INTERNET:
            res = self._try("internet ping", lambda: self.ping_fn(host))
            if res:
                out["internet"] = res
                if res["rtt_ms"] is not None:
                    break
        ts = self._try("tailscale", lambda: tailscale_summary(self.ts_fn()))
        out["tailscale"] = ts
        out["dns"] = self._dns(gw, ts and ts["state"] == "Running")
        out["link"] = self._try("link", lambda: link(iface, self.sys_root))
        if out["link"]:
            self._count_drops(out["link"])
        with self.lock:
            self.result = out
        return out

    def _dns(self, gw, ts_running, now=None):
        """Every DNS_EVERY seconds, or every run while something failed (or the servers changed)."""
        now = time.monotonic() if now is None else now
        key = (gw, bool(ts_running))
        healthy = self.dns and all(d["ok"] and d["adblock"] is not False for d in self.dns)
        if self.dns_at is not None and key == self.dns_key and healthy and now - self.dns_at < DNS_EVERY:
            return self.dns
        out = []
        if gw:
            out.append(self._try("router dns", lambda: self.dns_fn(gw, "Router")))
        if ts_running:
            out.append(self._try("tailscale dns", lambda: self.dns_fn(TS_DNS, "Tailscale")))
        self.dns, self.dns_at, self.dns_key = [d for d in out if d], now, key
        return self.dns

    def _count_drops(self, lk, now=None):
        """Adds drops_24h (link went down this often in the window) and window_s (how much
        of the day the agent has seen; less right after it starts)."""
        now = time.monotonic() if now is None else now
        cc = lk.get("carrier_changes")
        if cc is None:
            return
        self.carrier.append((now, lk["iface"], cc))
        while self.carrier and (now - self.carrier[0][0] > DROP_WINDOW or self.carrier[0][1] != lk["iface"]):
            self.carrier.popleft()
        first_t, _, first_cc = self.carrier[0]
        lk["drops_24h"] = max(0, cc - first_cc) // 2
        lk["window_s"] = round(now - first_t)

    def loop(self, stop):
        while not stop.is_set():
            self._try("check", self.run_once)
            stop.wait(self.interval)
