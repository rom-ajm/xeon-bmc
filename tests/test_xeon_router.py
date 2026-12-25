"""Tests for agent/xeon_router.py and the router parts of the helper and the admin API.
A fake GL.iNet answers every call; nothing reaches a real router. Standard library only."""

import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_admin as xa  # noqa: E402
import xeon_admin_helper as helper  # noqa: E402
import xeon_router as xr  # noqa: E402

XEON = "02:00:00:00:00:10"
PHONE = "02:00:00:00:00:26"
STRANGER = "02:00:00:00:00:40"
WIFI_KEY = "s3cret-wifi-pass"

STATE = {
    "system.get_info": {"firmware_version": "4.10.3", "board_info": {"model": "GL.iNet GL-BE3600", "hostname": "GL-BE3600"}},
    "system.get_status": {"system": {"uptime": 100.5, "cpu": {"temperature": 74}, "memory_total": 1000, "memory_free": 250,
                                     "load_average": [1.0, 1.0, 1.0], "lan_ip": "192.168.137.1"},
                          "service": [{"name": "adguard", "status": 1}]},
    "cable.get_status": {"status": 1, "protocol": "dhcp", "ipv4": {"ip": "192.168.0.20/24", "gateway": "192.168.0.1"}},
    "fan.get_status": {"speed": 1270},
    "clients.get_list": {"clients": [
        {"mac": XEON, "alias": "xeon", "ip": "192.168.137.10", "online": True, "iface": "cable", "remote": True, "class": "server"},
        {"mac": PHONE.lower(), "alias": "", "name": "iPhone", "ip": "192.168.137.226", "online": False, "iface": "5G", "class": "phone"},
        {"mac": STRANGER, "name": "", "ip": "192.168.137.240", "online": True, "iface": "2.4G"},
        {"mac": "not-a-mac"}]},
    "black_white_list.get_config": {"mode": "white", "white_mac": [XEON, PHONE, "02:00:00:00:00:50"]},
    "wifi.get_config": {"res": [{"band": "5G", "ifaces": [
        {"name": "wifi5g", "ssid": "HOME-WIFI", "enabled": True, "init": True, "guest": False, "iot": False, "hidden": False,
         "encryption": "psk2", "key": WIFI_KEY, "random_bssid": True, "bssid": "aa"},
        {"name": "guest5g", "ssid": "HOME-WIFI-Guest", "enabled": False, "init": False, "guest": True, "iot": False,
         "hidden": False, "encryption": "psk2", "key": "other-secret", "random_bssid": True, "bssid": "bb"},
        {"name": "open5g", "ssid": "Open", "enabled": True, "init": True, "guest": False, "iot": True,
         "hidden": False, "encryption": "none", "key": "", "random_bssid": True, "bssid": "cc"}]}]},
    "adguardhome.get_config": {"enabled": True, "dns_enabled": True},
    "tailscale.get_config": {"enabled": True, "lan_enabled": True, "run_exit_node": True, "wan_enabled": False, "masq": True,
                             "lan_ip": "192.168.137.0/24"},
    "tailscale.get_status": {"login_name": "rom@github", "address_v4": "100.98.134.27", "status": 3},
    "upgrade.check_firmware_online": {"current_version": "4.10.3"},
    "/control/stats": {"num_dns_queries": 100, "num_blocked_filtering": 20, "top_blocked_domains": [{"api.segment.io": 9}]},
    "/control/filtering/status": {"user_rules": ["||ads.example.com^", "@@||s.youtube.com^", "! a comment", "/regex/"],
                                  "filters": [{"name": "AdGuard DNS filter", "url": "https://f/1.txt", "enabled": True, "rules_count": 5}]},
}


class FakeRouter:
    """Speaks the router's JSON-RPC and AdGuard REST; records every change."""

    def __init__(self, password="router-pw", state=None):
        self.password, self.state = password, copy.deepcopy(state or STATE)
        self.sids, self.calls, self.logins = set(), [], 0
        self.nonce = "nonce1"

    def expected_hash(self):
        cipher = fake_crypt(self.password, 1, "salt")
        return hashlib.sha256(f"root:{cipher}:{self.nonce}".encode()).hexdigest()

    def __call__(self, method, path, body=None, headers=None):
        if path == "/rpc":
            req = json.loads(body)
            return 200, json.dumps(self.rpc(req["method"], req["params"])).encode()
        if not (headers or {}).get("Cookie", "").replace("Admin-Token=", "") in self.sids:
            return 401, b""
        self.calls.append((method, path, json.loads(body) if body else None))
        if method == "POST" and path == "/control/filtering/set_rules":
            self.state["/control/filtering/status"]["user_rules"] = json.loads(body)["rules"]
            return 200, b"OK"
        if method == "POST":
            return 200, b""
        return 200, json.dumps(self.state[path]).encode()

    def rpc(self, method, params):
        if method == "challenge":
            return {"result": {"salt": "salt", "alg": 1, "nonce": self.nonce, "hash-method": "sha256"}}
        if method == "login":
            if params["hash"] != self.expected_hash():
                return {"error": {"code": -32000, "message": "Access denied"}}
            self.logins += 1
            sid = f"sid{self.logins:08d}"
            self.sids.add(sid)
            return {"result": {"sid": sid}}
        sid, module, fn, args = params
        if sid not in self.sids:
            return {"error": {"code": -32000, "message": "Access denied"}}
        key = f"{module}.{fn}"
        if fn.startswith("set_") or fn in ("reboot", "upgrade_online"):
            self.calls.append((key, args))
            return {"result": {}}
        if key not in self.state:
            return {"error": {"code": -32601, "message": "Method not found"}}
        return {"result": self.state[key]}

    def changes(self):
        return [c for c in self.calls if not (c[0] == "GET")]


def fake_crypt(password, alg, salt):
    return f"$1${salt}${hashlib.md5(password.encode()).hexdigest()[:22]}"


def client(router, sid_path=None, clock=None):
    return xr.Client(router, lambda: router.password, sid_path=sid_path, crypt=fake_crypt,
                     **({"clock": clock} if clock else {}))


class LoginTest(unittest.TestCase):
    def test_login_and_session_reuse(self):
        r = FakeRouter()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sid")
            c = client(r, path)
            c.call("system", "get_info")
            c.call("system", "get_info")
            self.assertEqual(r.logins, 1)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            client(r, path).call("system", "get_info")  # the next helper run reuses the saved session
            self.assertEqual(r.logins, 1)
            t = [0.0]
            old = client(r, path, clock=lambda: t[0] + 10_000)  # long expired: sign in again
            old.call("system", "get_info")
            self.assertEqual(r.logins, 2)

    def test_expired_session_on_the_router_signs_in_again(self):
        r = FakeRouter()
        c = client(r)
        c.call("system", "get_info")
        r.sids.clear()
        self.assertEqual(c.call("system", "get_info")["firmware_version"], "4.10.3")
        self.assertEqual(r.logins, 2)

    def test_wrong_password(self):
        r = FakeRouter()
        c = xr.Client(r, lambda: "nope", crypt=fake_crypt)
        with self.assertRaisesRegex(xr.RouterError, "refused the stored password"):
            c.call("system", "get_info")
        with self.assertRaisesRegex(xr.RouterError, "no router password"):
            xr.Client(r, lambda: "", crypt=fake_crypt).call("system", "get_info")

    def test_openssl_crypt(self):
        self.assertTrue(xr.openssl_crypt("password", 1, "abcdefgh").startswith("$1$abcdefgh$"))
        for alg, salt in ((2, "abc"), (1, "a b"), (1, "x;rm"), (1, None), (1, "a" * 17)):
            with self.assertRaises(xr.RouterError):
                xr.openssl_crypt("password", alg, salt)
        with self.assertRaises(xr.RouterError):
            xr.openssl_crypt("pass\nword", 1, "abc")

    def test_adguard_only_under_control(self):
        with self.assertRaises(xr.RouterError):
            client(FakeRouter()).adguard("GET", "/cgi-bin/x")


class ReadTest(unittest.TestCase):
    def test_summary(self):
        out = xr.read_summary(client(FakeRouter()), mine={XEON})
        self.assertEqual(out["system"]["model"], "GL.iNet GL-BE3600")
        self.assertTrue(out["system"]["wan"]["up"])
        devs = {d["mac"]: d for d in out["devices"]["devices"]}
        self.assertEqual(out["devices"]["mode"], "white")
        self.assertTrue(devs[XEON]["protected"])
        self.assertTrue(devs[PHONE]["allowed"])
        self.assertFalse(devs[STRANGER]["allowed"])
        self.assertFalse(devs["02:00:00:00:00:50"]["seen"])  # on the allow list, never seen
        self.assertNotIn("not-a-mac", json.dumps(out))
        self.assertEqual(out["adguard"]["block"], ["ads.example.com"])
        self.assertEqual(out["adguard"]["allow"], ["s.youtube.com"])
        self.assertEqual(out["adguard"]["other_rules"], 1)  # the regex; the comment doesn't count
        self.assertEqual(out["tailscale"]["login"], "rom@github")

    def test_no_wifi_password_ever_in_the_summary(self):
        text = json.dumps(xr.read_summary(client(FakeRouter())))
        self.assertNotIn(WIFI_KEY, text)
        self.assertNotIn("other-secret", text)
        self.assertNotIn('"key"', text)

    def test_one_broken_part_leaves_the_rest(self):
        state = copy.deepcopy(STATE)
        del state["wifi.get_config"]
        out = xr.read_summary(client(FakeRouter(state=state)))
        self.assertIn("error", out["wifi"])
        self.assertIn("devices", out["devices"])

    def test_firmware(self):
        state = copy.deepcopy(STATE)
        self.assertIsNone(xr.firmware(client(FakeRouter(state=state)))["available"])
        state["upgrade.check_firmware_online"] = {"current_version": "4.10.3", "version": "4.11.0", "release_note": "fixes"}
        fw = xr.firmware(client(FakeRouter(state=state)))
        self.assertEqual((fw["available"], fw["notes"]), ("4.11.0", "fixes"))


class ChangeTest(unittest.TestCase):
    def setUp(self):
        self.r = FakeRouter()
        self.c = client(self.r)

    def go(self, **body):
        return xr.change(self.c, body, mine={XEON})

    def test_unknown_action(self):
        for body in ({"action": "exec"}, {}, None, {"action": "set_config"}):
            with self.assertRaises(ValueError):
                xr.change(self.c, body)

    def test_allow_and_block_on_the_allow_list(self):
        self.assertTrue(self.go(action="device_access", mac=STRANGER, allowed=True)["ok"])
        self.assertTrue(self.go(action="device_access", mac=PHONE.lower(), allowed=False)["ok"])
        self.assertEqual(self.r.changes(), [
            ("black_white_list.set_single_mac", {"mode": "white", "operate": "add", "mac": STRANGER}),
            ("black_white_list.set_single_mac", {"mode": "white", "operate": "del", "mac": PHONE})])

    def test_block_list_mode_flips_the_operation(self):
        state = copy.deepcopy(STATE)
        state["black_white_list.get_config"] = {"mode": "black", "black_mac": []}
        r = FakeRouter(state=state)
        xr.change(client(r), {"action": "device_access", "mac": PHONE, "allowed": False})
        self.assertEqual(r.changes(), [("black_white_list.set_single_mac", {"mode": "black", "operate": "add", "mac": PHONE})])

    def test_never_blocks_the_xeon_or_the_managing_device(self):
        out = self.go(action="device_access", mac=XEON, allowed=False)
        self.assertFalse(out["ok"])
        self.assertIn("cut off this dashboard", out["message"])
        state = copy.deepcopy(STATE)
        state["clients.get_list"]["clients"][1]["remote"] = True
        r = FakeRouter(state=state)
        self.assertFalse(xr.change(client(r), {"action": "device_access", "mac": PHONE, "allowed": False})["ok"])
        self.assertEqual(self.r.changes() + r.changes(), [])

    def test_device_checks(self):
        for body in ({"mac": "nope", "allowed": True}, {"mac": "11:22:33:44:55:66", "allowed": True}, {"mac": PHONE, "allowed": "yes"}):
            with self.assertRaises(ValueError):
                self.go(action="device_access", **body)
        state = copy.deepcopy(STATE)
        state["black_white_list.get_config"] = {"mode": ""}
        self.assertFalse(xr.change(client(FakeRouter(state=state)), {"action": "device_access", "mac": PHONE, "allowed": False})["ok"])
        self.assertEqual(self.go(action="device_access", mac=PHONE, allowed=True)["message"], "Nothing to change")

    def test_rename(self):
        self.go(action="device_name", mac=PHONE, name="Rom's iPhone")
        self.assertEqual(self.r.changes(), [("clients.set_info", {"mac": PHONE, "alias": "Rom's iPhone", "class": "phone"})])
        for name in ("", " padded ", "x" * 33, "bad\nname", 5):
            with self.assertRaises(ValueError):
                self.go(action="device_name", mac=PHONE, name=name)

    def test_wifi_on_off(self):
        self.go(action="wifi_enable", iface="wifi5g", enabled=False)
        self.assertEqual(self.r.changes(), [("wifi.set_config", {"iface_name": "wifi5g", "enabled": False})])
        self.assertFalse(self.go(action="wifi_enable", iface="guest5g", enabled=True)["ok"])  # never set up
        for iface in ("nope", "../x", None):
            with self.assertRaises(ValueError):
                self.go(action="wifi_enable", iface=iface, enabled=True)

    def test_wifi_rename_keeps_the_password(self):
        self.go(action="wifi_set", iface="wifi5g", ssid="NEW-NAME")
        (_, payload), = self.r.changes()
        self.assertEqual((payload["ssid"], payload["key"], payload["encryption"]), ("NEW-NAME", WIFI_KEY, "psk2"))

    def test_wifi_new_password(self):
        self.go(action="wifi_set", iface="wifi5g", ssid="HOME-WIFI", key="a-new-password")
        self.assertEqual(self.r.changes()[0][1]["key"], "a-new-password")
        for key in ("short", "x" * 64, "ünïcode-pass", "tab\there-pass"):
            with self.assertRaises(ValueError):
                self.go(action="wifi_set", iface="wifi5g", ssid="HOME-WIFI", key=key)
        self.assertFalse(self.go(action="wifi_set", iface="open5g", ssid="Open", key="password123")["ok"])
        with self.assertRaises(ValueError):
            self.go(action="wifi_set", iface="guest5g", ssid="Guest")  # never set up: needs a password
        with self.assertRaises(ValueError):
            self.go(action="wifi_set", iface="wifi5g", ssid="x" * 33)

    def test_wifi_key_is_returned_only_when_asked(self):
        self.assertEqual(self.go(action="wifi_key", iface="wifi5g")["key"], WIFI_KEY)
        self.assertEqual(self.r.changes(), [])

    def test_adguard_rules(self):
        self.go(action="adguard_rule", list="block", domain="Tracker.Example.com.", on=True)
        rules = self.r.state["/control/filtering/status"]["user_rules"]
        self.assertIn("||tracker.example.com^", rules)
        self.assertIn("/regex/", rules)  # rules this page didn't write stay
        self.go(action="adguard_rule", list="allow", domain="tracker.example.com", on=True)  # moves lists
        rules = self.r.state["/control/filtering/status"]["user_rules"]
        self.assertIn("@@||tracker.example.com^", rules)
        self.assertNotIn("||tracker.example.com^", rules)
        self.go(action="adguard_rule", list="allow", domain="tracker.example.com", on=False)
        self.assertNotIn("@@||tracker.example.com^", self.r.state["/control/filtering/status"]["user_rules"])
        for domain in ("", "*.x.com", "x", "a b.com", "||x.com^", "x.com/../", "-x.com"):
            with self.assertRaises(ValueError, msg=domain):
                self.go(action="adguard_rule", list="block", domain=domain, on=True)
        with self.assertRaises(ValueError):
            self.go(action="adguard_rule", list="regex", domain="x.com", on=True)

    def test_adguard_toggle_and_lists(self):
        self.go(action="adguard_enable", enabled=False)
        self.go(action="adguard_filter", url="https://f/1.txt", enabled=False)
        self.assertEqual(self.r.changes()[0], ("adguardhome.set_config", {"enabled": False, "dns_enabled": True}))
        self.assertEqual(self.r.changes()[1][2]["data"]["enabled"], False)
        with self.assertRaises(ValueError):
            self.go(action="adguard_filter", url="https://evil/list.txt", enabled=True)

    def test_tailscale_settings_merge(self):
        self.go(action="tailscale_set", setting="lan_enabled", on=False)
        (key, cfg), = self.r.changes()
        self.assertEqual(key, "tailscale.set_config")
        self.assertEqual((cfg["lan_enabled"], cfg["run_exit_node"], cfg["masq"]), (False, True, True))
        for setting in ("masq", "lan_ip", "x"):
            with self.assertRaises(ValueError):
                self.go(action="tailscale_set", setting=setting, on=True)

    def test_reboot_and_firmware(self):
        self.go(action="reboot")
        self.assertFalse(self.go(action="firmware_upgrade")["ok"])  # nothing newer
        self.assertEqual(self.r.changes(), [("system.reboot", {"delay": 1})])
        self.r.state["upgrade.check_firmware_online"]["version"] = "4.11.0"
        self.assertTrue(self.go(action="firmware_upgrade")["ok"])
        self.assertEqual(self.r.changes()[-1], ("upgrade.upgrade_online", {"keep_config": True, "keep_package": True}))


class PinTest(unittest.TestCase):
    def transport(self, d, der):
        t = xr.HttpsTransport("192.168.137.1", pin_file=os.path.join(d, "pin"))
        resp = SimpleNamespace(status=200, read=lambda n: b"{}")
        conn = SimpleNamespace(sock=SimpleNamespace(getpeercert=lambda binary_form: der), request=lambda *a, **k: None,
                               getresponse=lambda: resp, close=lambda: None)
        t._connect = lambda: conn
        return t

    def test_trust_on_first_use_then_refuse_a_change(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.transport(d, b"cert-one")("GET", "/x")[0], 200)
            self.assertEqual(self.transport(d, b"cert-one").pinned(), hashlib.sha256(b"cert-one").hexdigest())
            with self.assertRaises(xr.CertChanged):
                self.transport(d, b"cert-two")("GET", "/x")
            t = self.transport(d, b"cert-two")
            self.assertTrue(xr.change(None, {"action": "pin"}, transport=t)["ok"])
            self.assertEqual(t("GET", "/x")[0], 200)

    def test_router_host_must_be_private_ipv4(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "host")
            for text, want in (("192.168.8.1\n", "192.168.8.1"), ("8.8.8.8", xr.DEFAULT_HOST),
                               ("evil.example", xr.DEFAULT_HOST), ("fd00::1", xr.DEFAULT_HOST)):
                with open(p, "w") as f:
                    f.write(text)
                self.assertEqual(xr.router_host(p), want)
            self.assertEqual(xr.router_host(os.path.join(d, "missing")), xr.DEFAULT_HOST)


class HelperRouterTest(unittest.TestCase):
    def run_helper(self, argv, stdin="", unlocked=True, router=None):
        r = router or FakeRouter()
        fake_lib = SimpleNamespace(**{k: getattr(xr, k) for k in ("read_summary", "firmware", "change", "CertChanged", "RouterError")},
                                   own_macs=lambda: {XEON})
        buf, stamped = io.StringIO(), []
        with mock.patch.object(helper, "router_lib", return_value=fake_lib), \
                mock.patch.object(helper, "router_client", return_value=(client(r), r)), \
                mock.patch("os.geteuid", return_value=0), mock.patch.object(helper, "unlocked", return_value=unlocked), \
                mock.patch.object(helper, "stamp_unlocked", lambda: stamped.append(1)), \
                mock.patch.object(helper.sys, "stdin", io.StringIO(stdin)), redirect_stdout(buf):
            code = helper.main(argv)
        return code, json.loads(buf.getvalue().strip().splitlines()[-1]), r, bool(stamped)

    def test_reads_need_no_unlock(self):
        code, out, _, _ = self.run_helper(["router-read"], unlocked=False)
        self.assertEqual(code, 0)
        self.assertIn("devices", out["router"])
        self.assertEqual(self.run_helper(["router-firmware"], unlocked=False)[1]["firmware"]["current"], "4.10.3")

    def test_changes_need_the_unlock(self):
        code, out, r, _ = self.run_helper(["router"], json.dumps({"action": "reboot"}), unlocked=False)
        self.assertEqual((code, out.get("locked")), (1, True))
        self.assertEqual(r.changes(), [])
        code, out, r, stamped = self.run_helper(["router"], json.dumps({"action": "reboot"}))
        self.assertEqual((code, stamped, r.changes()), (0, True, [("system.reboot", {"delay": 1})]))

    def test_bad_input(self):
        for stdin in ("not json", "x" * (helper.MAX_ROUTER_BODY + 1), json.dumps({"action": "wifi_enable", "iface": "nope", "enabled": True})):
            code, out, _, stamped = self.run_helper(["router"], stdin)
            self.assertEqual((code, out["ok"], stamped), (1, False, False))

    def test_wifi_key_comes_back_in_the_reply(self):
        _, out, _, _ = self.run_helper(["router"], json.dumps({"action": "wifi_key", "iface": "wifi5g"}))
        self.assertEqual(out["key"], WIFI_KEY)

    def test_changed_certificate_is_reported(self):
        class Bad(FakeRouter):
            def __call__(self, *a, **k):
                raise xr.CertChanged("the router's certificate changed since it was trusted")
        _, out, _, _ = self.run_helper(["router-read"], router=Bad())
        self.assertEqual((out["ok"], out["cert_changed"]), (False, True))

    def test_lib_folder_must_be_roots(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "xeon_router.py"), "w").close()
            real_import = __import__

            def no_router(name, *a, **k):
                if name == "xeon_router":
                    raise ImportError(name)
                return real_import(name, *a, **k)
            with mock.patch("builtins.__import__", no_router):
                with self.assertRaises(RuntimeError):  # owned by the test user, not root
                    helper.router_lib(d)


class AdminRouterTest(unittest.TestCase):
    def test_request_shape(self):
        admin = xa.Admin(dev=True)
        for body in ({"action": "exec"}, {"action": "reboot", "cmd": "x"}, {"action": "wifi_set", "ssid": 5},
                     {"action": "device_access", "mac": "x" * 400}, "reboot"):
            ok, message, _ = admin.router_act(body)
            self.assertFalse(ok, body)

    def test_sends_json_on_stdin_never_argv(self):
        admin = xa.Admin()
        seen = []
        with mock.patch.object(admin, "_helper", lambda args, stdin=b"": seen.append((args, stdin)) or {"ok": True, "message": "ok"}):
            ok, _, _ = admin.router_act({"action": "wifi_set", "iface": "wifi5g", "ssid": "N", "key": "secretpass"})
        self.assertTrue(ok)
        (args, stdin), = seen
        self.assertEqual(args, ["router"])
        self.assertEqual(json.loads(stdin)["key"], "secretpass")

    def test_router_read_is_cached_and_errors_are_shown(self):
        admin = xa.Admin()
        calls = []
        with mock.patch.object(admin, "_helper", lambda args, stdin=b"": calls.append(args) or {"ok": False, "message": "boom", "cert_changed": True}):
            a, b = admin.router(), admin.router()
        self.assertEqual(len(calls), 1)
        self.assertEqual((a["ok"], a["message"], a["cert_changed"]), (False, "boom", True))
        self.assertIs(a, b)

    def test_dev_router(self):
        r = xa.Admin(dev=True).router()
        self.assertTrue(r["ok"])
        self.assertTrue(r["devices"]["devices"])


if __name__ == "__main__":
    unittest.main()
