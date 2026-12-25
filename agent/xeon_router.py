"""The GL.iNet router (Slate 7, firmware 4.x) for the System tab's Router section.

Only the root helper (xeon_admin_helper.py) uses this. The router's admin password is in
root-only /etc/xeon-admin/router-password, so the web service can't sign in to the router
itself: it asks the helper, which re-checks every change here.

How the router's API works (read from its own web app, gl-sdk4-ui):
  POST /rpc {"method": "challenge", "params": {"username": "root"}} -> salt, alg, nonce
  hash = <hash-method>("root:" + crypt(password, alg, salt) + ":" + nonce)
  POST /rpc {"method": "login", "params": {"username": "root", "hash": hash}} -> sid
  POST /rpc {"method": "call", "params": [sid, module, method, {params}]}
  AdGuard Home's own API sits behind the same login at /control/... (cookie Admin-Token=sid).

The router's certificate is self-signed, so it is pinned: the first connection stores its
SHA-256 in /etc/xeon-admin/router-cert-sha256, and a different one is refused until the
"pin" action (which needs the unlock) trusts the new one.
"""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import subprocess
import time

HOST_FILE = "/etc/xeon-admin/router-host"  # optional; default below
DEFAULT_HOST = "192.168.137.1"
PASSWORD_FILE = "/etc/xeon-admin/router-password"
PIN_FILE = "/etc/xeon-admin/router-cert-sha256"
OPENSSL = "/usr/bin/openssl"
TIMEOUT_S = 20
SID_MAX_S = 240  # the router drops idle sessions after a few minutes; sign in again before that
MAX_REPLY = 4 << 20
MAX_RULES = 1000

MAC_RE = re.compile(r"\A[0-9A-F]{2}(:[0-9A-F]{2}){5}\Z")
IFACE_RE = re.compile(r"\A[a-z0-9_]{1,16}\Z")
SALT_RE = re.compile(r"\A[A-Za-z0-9./]{1,16}\Z")
SID_RE = re.compile(r"\A[A-Za-z0-9]{8,128}\Z")
DOMAIN_RE = re.compile(r"\A(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]\Z")
PIN_RE = re.compile(r"\A[0-9a-f]{64}\Z")
ALGS = {1: "-1", 5: "-5", 6: "-6"}
HASHES = ("md5", "sha256", "sha512")
TS_SETTINGS = ("enabled", "lan_enabled", "run_exit_node", "wan_enabled")
CHANGES = ("device_access", "device_name", "wifi_enable", "wifi_set", "wifi_key", "adguard_enable",
           "adguard_rule", "adguard_filter", "tailscale_set", "reboot", "firmware_upgrade", "pin")


class RouterError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class CertChanged(RouterError):
    pass


def read_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def router_host(path=HOST_FILE):
    """A private IPv4 address from the root-owned file, else the default."""
    text = (read_file(path) or "").strip()
    try:
        ip = ipaddress.ip_address(text)
        return str(ip) if ip.version == 4 and ip.is_private else DEFAULT_HOST
    except ValueError:
        return DEFAULT_HOST


def own_macs(sys_net="/sys/class/net"):
    """This machine's MAC addresses: the router must never cut the xeon off."""
    out = set()
    try:
        names = os.listdir(sys_net)
    except OSError:
        return out
    for name in names:
        mac = (read_file(os.path.join(sys_net, name, "address")) or "").strip().upper()
        if MAC_RE.match(mac) and mac != "00:00:00:00:00:00":
            out.add(mac)
    return out


def openssl_crypt(password, alg, salt):
    """crypt(3) through openssl (Python 3.13 has no crypt module). The password goes on stdin."""
    if alg not in ALGS or not isinstance(salt, str) or not SALT_RE.match(salt):
        raise RouterError("the router asked for an unknown login scheme")
    if "\n" in password or "\r" in password:
        raise RouterError("the stored router password has a line break in it")
    r = subprocess.run([OPENSSL, "passwd", ALGS[alg], "-salt", salt, "-stdin"], input=password + "\n",
                       capture_output=True, text=True, timeout=10, check=False,
                       env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    out = r.stdout.strip()
    if r.returncode != 0 or not out.startswith("$"):
        raise RouterError("openssl couldn't hash the router password")
    return out


# --------------------------------------------------------------------------
# Talking to the router
# --------------------------------------------------------------------------
class HttpsTransport:
    """HTTPS to the router with its certificate pinned (trust on first use)."""

    def __init__(self, host, pin_file=PIN_FILE):
        self.host, self.pin_file = host, pin_file

    def pinned(self):
        pin = (read_file(self.pin_file) or "").strip().lower()
        return pin if PIN_RE.match(pin) else None

    def fingerprint(self, conn):
        der = conn.sock.getpeercert(binary_form=True)
        return hashlib.sha256(der).hexdigest()

    def pin_now(self):
        """Trust whatever certificate the router shows now."""
        conn = self._connect()
        try:
            fp = self.fingerprint(conn)
        finally:
            conn.close()
        self._write_pin(fp)
        return fp

    def _write_pin(self, fp):
        tmp = self.pin_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(fp + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.pin_file)

    def _connect(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # self-signed; the pin below is the check
        conn = http.client.HTTPSConnection(self.host, 443, timeout=TIMEOUT_S, context=ctx)
        conn.connect()
        return conn

    def __call__(self, method, path, body=None, headers=None):
        conn = self._connect()
        try:
            fp, pin = self.fingerprint(conn), self.pinned()
            if pin is None:
                self._write_pin(fp)
            elif fp != pin:
                raise CertChanged("the router's certificate changed since it was trusted")
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            return r.status, r.read(MAX_REPLY + 1)[:MAX_REPLY]
        finally:
            conn.close()


class Client:
    def __init__(self, transport, password_fn, sid_path=None, crypt=openssl_crypt, clock=time.time):
        self.transport, self.password_fn, self.sid_path = transport, password_fn, sid_path
        self.crypt, self.clock = crypt, clock
        self._sid = None

    def rpc(self, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        status, data = self.transport("POST", "/rpc", body, {"Content-Type": "application/json"})
        if status != 200:
            raise RouterError(f"the router answered HTTP {status}")
        try:
            reply = json.loads(data)
        except ValueError:
            raise RouterError("the router sent something that isn't JSON") from None
        if not isinstance(reply, dict):
            raise RouterError("odd answer from the router")
        if isinstance(reply.get("error"), dict):
            err = reply["error"]
            raise RouterError(str(err.get("message") or "the router refused")[:200], err.get("code"))
        return reply.get("result")

    def login(self):
        password = self.password_fn()
        if not password:
            raise RouterError("no router password stored (/etc/xeon-admin/router-password)")
        ch = self.rpc("challenge", {"username": "root"})
        if not isinstance(ch, dict) or ch.get("hash-method") not in HASHES or not isinstance(ch.get("nonce"), str):
            raise RouterError("the router's login challenge looks wrong")
        cipher = self.crypt(password, ch.get("alg"), ch.get("salt"))
        digest = hashlib.new(ch["hash-method"], f"root:{cipher}:{ch['nonce']}".encode()).hexdigest()
        try:
            res = self.rpc("login", {"username": "root", "hash": digest})
        except RouterError as e:
            raise RouterError("the router refused the stored password" if e.code == -32000 else str(e)) from None
        sid = res.get("sid") if isinstance(res, dict) else None
        if not isinstance(sid, str) or not SID_RE.match(sid):
            raise RouterError("the router's login answer looks wrong")
        self._sid = sid
        self._save_sid(sid)
        return sid

    def _save_sid(self, sid):
        if not self.sid_path:
            return
        tmp = self.sid_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"sid": sid, "t": self.clock()}, f)
        os.replace(tmp, self.sid_path)

    def sid(self):
        if self._sid:
            return self._sid
        try:
            saved = json.loads(read_file(self.sid_path) or "null") if self.sid_path else None
        except ValueError:
            saved = None
        if (isinstance(saved, dict) and isinstance(saved.get("sid"), str) and SID_RE.match(saved["sid"])
                and isinstance(saved.get("t"), (int, float)) and 0 <= self.clock() - saved["t"] < SID_MAX_S):
            self._sid = saved["sid"]
            return self._sid
        return self.login()

    def call(self, module, method, params=None):
        for attempt in (0, 1):
            try:
                result = self.rpc("call", [self.sid(), module, method, params or {}])
                self._save_sid(self._sid)  # still good: keep using it
                return result if result is not None else {}
            except RouterError as e:
                if attempt == 0 and e.code == -32000:  # "Access denied": the session ran out
                    self._sid = None
                    self.login()
                    continue
                raise

    def adguard(self, method, path, body=None):
        if not path.startswith("/control/"):
            raise RouterError("not an AdGuard path")
        for attempt in (0, 1):
            headers = {"Cookie": f"Admin-Token={self.sid()}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            status, raw = self.transport(method, path, data, headers)
            if status in (401, 403) and attempt == 0:
                self._sid = None
                self.login()
                continue
            if status != 200:
                raise RouterError(f"AdGuard answered HTTP {status}")
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except ValueError:
                if method == "POST":  # some versions answer a change with a plain "OK"
                    return {}
                raise RouterError("AdGuard sent something that isn't JSON") from None


# --------------------------------------------------------------------------
# Reading: one summary for the page. Wi-Fi passwords never go in it.
# --------------------------------------------------------------------------
def _d(v):
    return v if isinstance(v, dict) else {}


def _l(v):
    return v if isinstance(v, list) else []


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _s(v, n=64):
    return str(v)[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


def access_lists(bw):
    bw = _d(bw)
    mode = bw.get("mode") if bw.get("mode") in ("white", "black") else None
    white = {str(m).upper() for m in _l(bw.get("white_mac"))}
    black = {str(m).upper() for m in _l(bw.get("black_mac"))}
    return mode, white, black


def is_allowed(mac, mode, white, black):
    return mac in white if mode == "white" else mac not in black


def summarize_system(info, status, cable, fan):
    info, st = _d(info), _d(_d(status).get("system"))
    board, cable = _d(info.get("board_info")), _d(cable)
    v4 = _d(cable.get("ipv4"))
    return {"model": _s(board.get("model") or info.get("model")), "hostname": _s(board.get("hostname")),
            "firmware": _s(info.get("firmware_version"), 32), "firmware_date": _s(info.get("firmware_date"), 32),
            "uptime_s": _int(st.get("uptime")), "cpu_temp_c": _int(_d(st.get("cpu")).get("temperature")),
            "memory_total": _int(st.get("memory_total")), "memory_free": _int(st.get("memory_free")),
            "load": [x for x in _l(st.get("load_average"))[:3] if isinstance(x, (int, float))],
            "lan_ip": _s(st.get("lan_ip"), 40),
            "wan": {"up": cable.get("status") == 1, "ip": _s(v4.get("ip"), 50), "gateway": _s(v4.get("gateway"), 40),
                    "protocol": _s(cable.get("protocol"), 16)},
            "fan_rpm": _int(_d(fan).get("speed")),
            "services": {_s(x.get("name"), 32): x.get("status") == 1 for x in map(_d, _l(_d(status).get("service")))
                         if x.get("name")}}


def summarize_devices(clients, bw, mine):
    mode, white, black = access_lists(bw)
    out, seen = [], set()
    for c in map(_d, _l(_d(clients).get("clients"))):
        mac = str(c.get("mac") or "").upper()
        if not MAC_RE.match(mac) or mac in seen:
            continue
        seen.add(mac)
        out.append({"mac": mac, "name": _s(c.get("alias") or c.get("name")), "vendor_name": _s(c.get("name")),
                    "ip": _s(c.get("ip"), 40), "online": bool(c.get("online")), "iface": _s(c.get("iface"), 16),
                    "class": _s(c.get("class"), 24), "rx_bps": _int(c.get("rx")), "tx_bps": _int(c.get("tx")),
                    "total_rx": _int(c.get("total_rx")), "total_tx": _int(c.get("total_tx")),
                    "allowed": is_allowed(mac, mode, white, black), "protected": bool(c.get("remote")) or mac in mine,
                    "seen": True})
    for mac in sorted((white if mode == "white" else set()) - seen):  # allowed but never seen (e.g. the BMC)
        if MAC_RE.match(mac):
            out.append({"mac": mac, "name": "", "vendor_name": "", "ip": "", "online": False, "iface": "", "class": "",
                        "rx_bps": None, "tx_bps": None, "total_rx": None, "total_tx": None, "allowed": True,
                        "protected": mac in mine, "seen": False})
    out.sort(key=lambda d: (not d["online"], not d["seen"], d["name"].lower() or "~", d["mac"]))
    return {"mode": mode, "devices": out}


def wifi_ifaces(config):
    """-> [{name, band, kind, ssid, enabled, ...}] including the key (for the helper only)."""
    out = []
    for band in map(_d, _l(_d(config).get("res"))):
        for i in map(_d, _l(band.get("ifaces"))):
            name = i.get("name")
            if not isinstance(name, str) or not IFACE_RE.match(name):
                continue
            out.append({"name": name, "band": _s(band.get("band"), 8), "ssid": _s(i.get("ssid"), 64),
                        "kind": "guest" if i.get("guest") else "iot" if i.get("iot") else "main",
                        "enabled": bool(i.get("enabled")), "init": bool(i.get("init")), "hidden": bool(i.get("hidden")),
                        "encryption": _s(i.get("encryption"), 16), "random_bssid": i.get("random_bssid"),
                        "bssid": i.get("bssid"), "key": i.get("key")})
    return out


def summarize_wifi(config):
    keep = ("name", "band", "ssid", "kind", "enabled", "init", "hidden", "encryption")
    return {"ifaces": [{k: i[k] for k in keep} for i in wifi_ifaces(config)]}


def rule_domain(rule):
    """'||ads.example.com^' -> ('block', 'ads.example.com'); '@@||x.com^' -> ('allow', 'x.com')."""
    if not isinstance(rule, str):
        return None
    kind, body = ("allow", rule[2:]) if rule.startswith("@@") else ("block", rule)
    if body.startswith("||") and body.endswith("^") and DOMAIN_RE.match(body[2:-1]):
        return kind, body[2:-1]
    return None


def make_rule(kind, domain):
    return ("@@" if kind == "allow" else "") + f"||{domain}^"


def summarize_adguard(cfg, stats, filtering):
    cfg, stats, filtering = _d(cfg), _d(stats), _d(filtering)
    rules = [r for r in _l(filtering.get("user_rules")) if isinstance(r, str)]
    block, allow, other = [], [], 0
    for r in rules:
        parsed = rule_domain(r)
        if parsed is None:
            other += bool(r.strip()) and not r.lstrip().startswith("!")
        else:
            (allow if parsed[0] == "allow" else block).append(parsed[1])
    top = []
    for item in _l(stats.get("top_blocked_domains"))[:8]:
        for dom, n in _d(item).items():
            if isinstance(n, int):
                top.append([_s(dom, 120), n])
    return {"enabled": bool(cfg.get("enabled")), "dns_enabled": bool(cfg.get("dns_enabled")),
            "queries": _int(stats.get("num_dns_queries")), "blocked": _int(stats.get("num_blocked_filtering")),
            "top_blocked": top, "block": sorted(block), "allow": sorted(allow), "other_rules": other,
            "filters": [{"name": _s(f.get("name"), 80), "url": _s(f.get("url"), 300), "enabled": bool(f.get("enabled")),
                         "rules": _int(f.get("rules_count"))} for f in map(_d, _l(filtering.get("filters")))]}


def summarize_tailscale(cfg, status):
    cfg, status = _d(cfg), _d(status)
    return {**{k: bool(cfg.get(k)) for k in TS_SETTINGS}, "lan_ip": _s(cfg.get("lan_ip"), 40),
            "login": _s(status.get("login_name"), 80), "ip": _s(status.get("address_v4"), 40),
            "status": _int(status.get("status"))}


def read_summary(c, mine=frozenset(), clock=time.time):
    """Everything the Router section shows. A part that fails says so; the rest still shows."""
    out = {"ok": True, "checked": round(clock())}

    def part(name, fn):
        try:
            out[name] = fn()
        except CertChanged:
            raise
        except (RouterError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            out[name] = {"error": str(e)[:200] or type(e).__name__}

    def opt(module, method):
        try:
            return c.call(module, method)
        except RouterError:
            return {}
    part("system", lambda: summarize_system(c.call("system", "get_info"), c.call("system", "get_status"),
                                            opt("cable", "get_status"), opt("fan", "get_status")))
    part("devices", lambda: summarize_devices(c.call("clients", "get_list"), c.call("black_white_list", "get_config"), mine))
    part("wifi", lambda: summarize_wifi(c.call("wifi", "get_config")))
    part("adguard", lambda: summarize_adguard(c.call("adguardhome", "get_config"), c.adguard("GET", "/control/stats"),
                                              c.adguard("GET", "/control/filtering/status")))
    part("tailscale", lambda: summarize_tailscale(c.call("tailscale", "get_config"), c.call("tailscale", "get_status")))
    return out


def firmware(c):
    """Is there a newer firmware? (The router asks GL.iNet's server; it can take a while.)"""
    r = _d(c.call("upgrade", "check_firmware_online"))
    new = _s(r.get("version"), 32)
    return {"ok": True, "current": _s(r.get("current_version"), 32), "current_date": _s(r.get("current_compile_time"), 32),
            "available": new if new and new != _s(r.get("current_version"), 32) else None,
            "notes": _s(r.get("release_note") or r.get("release_notes"), 4000)}


# --------------------------------------------------------------------------
# Changes: a fixed list, every argument checked against what the router has now
# --------------------------------------------------------------------------
def _bool(body, key):
    v = body.get(key)
    if not isinstance(v, bool):
        raise ValueError(f"{key} must be true or false")
    return v


def _mac(body):
    mac = body.get("mac")
    if not isinstance(mac, str) or not MAC_RE.match(mac.upper()):
        raise ValueError("not a MAC address")
    return mac.upper()


def _text(v, what, lo, hi, ascii_only=False):
    if not isinstance(v, str) or v != v.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
        raise ValueError(f"{what} can't have control characters or spaces at the ends")
    n = len(v.encode("utf-8"))
    if not lo <= n <= hi or (ascii_only and not v.isascii()):
        raise ValueError(f"{what} must be {lo} to {hi} {'ASCII characters' if ascii_only else 'bytes'}")
    return v


def _iface(c, body):
    name = body.get("iface")
    if not isinstance(name, str) or not IFACE_RE.match(name):
        raise ValueError("not a Wi-Fi network name")
    for i in wifi_ifaces(c.call("wifi", "get_config")):
        if i["name"] == name:
            return i
    raise ValueError("the router has no such Wi-Fi network")


def change(c, body, mine=frozenset(), transport=None):
    """-> reply dict {"ok", "message", ...}. Raises ValueError for a bad request."""
    if not isinstance(body, dict) or body.get("action") not in CHANGES:
        raise ValueError("unknown router action")
    action = body["action"]

    if action == "device_access":
        mac, allowed = _mac(body), _bool(body, "allowed")
        dev = summarize_devices(c.call("clients", "get_list"), c.call("black_white_list", "get_config"), mine)
        found = next((d for d in dev["devices"] if d["mac"] == mac), None)
        if not found:
            raise ValueError("the router doesn't know that device")
        if not allowed and found["protected"]:
            return {"ok": False, "message": "That's the xeon (or the device the router is managed from). "
                                            "Blocking it would cut off this dashboard."}
        if dev["mode"] is None:
            return {"ok": False, "message": "The router's access control is off. Turn on an allow or block list in its Clients page first."}
        if found["allowed"] == allowed:
            return {"ok": True, "message": "Nothing to change"}
        operate = ("add" if allowed else "del") if dev["mode"] == "white" else ("del" if allowed else "add")
        c.call("black_white_list", "set_single_mac", {"mode": dev["mode"], "operate": operate, "mac": mac})
        return {"ok": True, "message": f"{found['name'] or mac} {'can use the internet now' if allowed else 'is blocked now'}"}

    if action == "device_name":
        mac, alias = _mac(body), _text(body.get("name"), "The name", 1, 32)
        clients = {str(x.get("mac") or "").upper(): x for x in map(_d, _l(_d(c.call("clients", "get_list")).get("clients")))}
        if mac not in clients:
            raise ValueError("the router doesn't know that device")
        c.call("clients", "set_info", {"mac": mac, "alias": alias, "class": _s(clients[mac].get("class"), 24)})
        return {"ok": True, "message": f"Renamed to {alias}"}

    if action == "wifi_enable":
        i, on = _iface(c, body), _bool(body, "enabled")
        if on and not i["init"]:
            return {"ok": False, "message": "This network was never set up. Set its name and password here first."}
        c.call("wifi", "set_config", {"iface_name": i["name"], "enabled": on})
        return {"ok": True, "message": f"{i['ssid'] or i['name']} is {'on' if on else 'off'}"}

    if action == "wifi_set":
        i = _iface(c, body)
        ssid = _text(body.get("ssid"), "The network name", 1, 32)
        key = body.get("key")
        if key is not None:
            if i["encryption"] in ("", "none"):
                return {"ok": False, "message": "This network has no password (it's open). Change that in the router's own page."}
            _text(key, "The password", 8, 63, ascii_only=True)
        elif not i["init"] and i["encryption"] not in ("", "none"):
            raise ValueError("set a password for a network that was never set up")
        payload = {"iface_name": i["name"], "ssid": ssid, "encryption": i["encryption"],
                   "key": key if key is not None else i["key"], "hidden": i["hidden"],
                   "random_bssid": i["random_bssid"], "bssid": i["bssid"]}
        c.call("wifi", "set_config", payload)
        return {"ok": True, "message": f"Saved. Devices on {i['ssid'] or i['name']} reconnect"
                                       + (" with the new password." if key is not None else ".")}

    if action == "wifi_key":
        i = _iface(c, body)
        return {"ok": True, "message": "", "key": i["key"] if isinstance(i["key"], str) else ""}

    if action == "adguard_enable":
        on = _bool(body, "enabled")
        cfg = _d(c.call("adguardhome", "get_config"))
        c.call("adguardhome", "set_config", {"enabled": on, "dns_enabled": bool(cfg.get("dns_enabled", True))})
        return {"ok": True, "message": f"Ad blocking is {'on' if on else 'off'}"}

    if action == "adguard_rule":
        kind, on = body.get("list"), _bool(body, "on")
        domain = body.get("domain")
        if kind not in ("block", "allow"):
            raise ValueError("list must be block or allow")
        domain = domain.strip().lower().rstrip(".") if isinstance(domain, str) else ""
        if not DOMAIN_RE.match(domain):
            raise ValueError("not a domain name (like ads.example.com)")
        rules = [r for r in _l(_d(c.adguard("GET", "/control/filtering/status")).get("user_rules")) if isinstance(r, str)]
        mine_rules = {make_rule("block", domain), make_rule("allow", domain)}
        new = [r for r in rules if r not in mine_rules]  # one domain sits in one list at a time
        if on:
            new.append(make_rule(kind, domain))
        if len(new) > MAX_RULES:
            return {"ok": False, "message": f"That's over {MAX_RULES} custom rules"}
        c.adguard("POST", "/control/filtering/set_rules", {"rules": new})
        verb = ("always blocked" if kind == "block" else "never blocked") if on else "back to normal"
        return {"ok": True, "message": f"{domain} is {verb}"}

    if action == "adguard_filter":
        url, on = body.get("url"), _bool(body, "enabled")
        filters = _l(_d(c.adguard("GET", "/control/filtering/status")).get("filters"))
        f = next((x for x in map(_d, filters) if isinstance(url, str) and x.get("url") == url), None)
        if not f:
            raise ValueError("AdGuard has no such list")
        c.adguard("POST", "/control/filtering/set_url",
                  {"url": url, "whitelist": False, "data": {"name": f.get("name") or "", "url": url, "enabled": on}})
        return {"ok": True, "message": f"{f.get('name') or 'The list'} is {'on' if on else 'off'}"}

    if action == "tailscale_set":
        key, on = body.get("setting"), _bool(body, "on")
        if key not in TS_SETTINGS:
            raise ValueError("not a Tailscale setting")
        cfg = _d(c.call("tailscale", "get_config"))
        if not cfg:
            raise RouterError("the router didn't send its Tailscale settings")
        c.call("tailscale", "set_config", {**cfg, key: on})
        return {"ok": True, "message": "Saved. Tailscale on the router takes a few seconds to pick it up."}

    if action == "reboot":
        c.call("system", "reboot", {"delay": 1})
        return {"ok": True, "message": "The router is restarting. The network is back in about 2 minutes."}

    if action == "firmware_upgrade":
        fw = firmware(c)
        if not fw["available"]:
            return {"ok": False, "message": f"No newer firmware than {fw['current'] or 'this one'}."}
        c.call("upgrade", "upgrade_online", {"keep_config": True, "keep_package": True})
        return {"ok": True, "message": f"Installing {fw['available']}. The router restarts by itself; "
                                       "the network is down for a few minutes."}

    if action == "pin":
        if transport is None or not hasattr(transport, "pin_now"):
            raise ValueError("nothing to pin")
        fp = transport.pin_now()
        return {"ok": True, "message": f"Trusting the router's certificate {fp[:16]}…"}

    raise ValueError("unknown router action")
