# Xeon BMC

A live dashboard (read-only unless you enable controls) for a Supermicro server's BMC, built for my dual-Xeon
workstation (Supermicro X11DAi-N, 2× Xeon Gold 6252, Intel Optane persistent memory).

![Xeon BMC dashboard](docs/screenshot.png)

It reads the BMC over **IPMI** (via `ipmitool`) and the host through a small read-only
agent, and shows:

- A **header** that is also the control panel: the power button opens a menu (power on,
  shut down, reset, power cycle, force off, identify LED; each confirmed, off unless enabled),
  the Health pill shows open alarms, the BMC pill opens the BMC web page
- **Board**: an interactive diagram with sockets (temperature and load rings), every DIMM slot,
  fans, VRMs, chipset, BMC, ports and the PCIe cards in their real slots (SLOT6 is the top one).
  Click a part for a one-line summary, a chart and the key facts; with nothing selected it lists
  what needs attention
- **Performance**: a task-manager view. CPU, memory, each disk, the internet and each network
  link on the left with a small graph; the selected one gets full charts (10 min, 1 h or 24 h)
  and stats. Internet is a network health check: ping times to the router and the internet,
  whether DNS works and blocks ads (through the router and through Tailscale), the link speed
  and drops, and which Tailscale devices are online
- **Processes**: every process from the host agent, grouped by name, sortable and filterable
- **System**: Health (the BMC event log, where an alarm and its "cleared" entry show as one row
  with how long it lasted, and the board sensors), then, when the xeon's admin API is
  installed: services (restart, stop, start, start at boot or not, their logs, favorites pinned
  to the top), updates (check, install, full upgrade, watch the output), the system journal
  (with a live follow mode), the router, and links into Cockpit. The power menu gains a clean
  Restart OS / Shut down OS. Changes ask for your password, like sudo
  (see [docs/system-tab.md](docs/system-tab.md))
- **Alerts**: notifications to the installed app on your phone or laptop when the xeon turns
  off or stops answering, runs hot, logs a BMC alarm, a service fails, security updates wait,
  or an update job finishes (Settings, Alerts)
- **Settings**: theme, units, refresh rate, alerts, and links (BMC web page, Cockpit, remote desktop)

**Demo:** open `index.html?demo` (or any copy of the page with no helper behind it) and
it simulates a full boot in your browser.

## How it works

```
laptop / phone ──Tailscale HTTPS──> Jetson: tailscale serve :8443
                                      └─> xeon_bmc.py (127.0.0.1:8765)
                                            └─ipmitool (IPMI over LAN)─> BMC 192.168.137.50
                                               (Jetson Ethernet <-> xeon LAN1, private cable)
```

`xeon_bmc.py` is a small Python helper (standard library only) that polls the BMC every
few seconds and serves `index.html` plus a JSON endpoint (`/api/state`). Browsers can't
talk to the BMC directly, which is why the helper exists.

**Data sources** (`--source`):

- `ipmi` (default): runs `ipmitool -I lanplus -L USER` reads (`sdr`, `sensor`,
  `sel elist`, `chassis status`, `mc info`, `fru print`). Free, and works with a
  User-privilege account. IPMI can't report CPU models or DIMM sizes, so those come from
  `host_info.json`; live per-DIMM sensors still flag missing or unexpected modules.
- `redfish`: the original Redfish client. On this X11 board almost every endpoint
  returns `403 Not licensed ... SUM DCMS OOB` without Supermicro's paid license, so it
  is only useful if you buy one.

## Run it

Python 3.8+ and `ipmitool` (`sudo apt install ipmitool`). No Python packages.

```bash
# Simulated data, no server needed
python3 xeon_bmc.py --demo

# Live (from a machine that can reach the BMC, e.g. the Jetson)
python3 xeon_bmc.py --host 192.168.137.50 --user dashboard
# (asks for the BMC password; or set BMC_PASSWORD in the environment)

# Tests (standard library only)
python3 -m unittest discover -s tests -v
```

Then open <http://127.0.0.1:8765>. Press F11 for full screen.

| Option | Meaning |
|---|---|
| `--host` | BMC IP or hostname |
| `--user` | BMC user. Use a read-only one (see below), not `ADMIN` |
| `--port` | Local port (default 8765) |
| `--interval` | Poll interval in seconds (default 3) |
| `--ca-cert` | Verify the BMC certificate against this file |
| `--allow-host` | Extra Host name to accept, e.g. the Tailscale name (repeatable) |
| `--source` | `ipmi` (default) or `redfish` (needs the Supermicro license) |
| `--host-info` | Static CPU / DIMM facts for the ipmi source (default `host_info.json`) |
| `--password-file` | Read the BMC password from a file |
| `--check` | Log in, print whether each read works for this account, exit |
| `--admin-url` | The xeon's admin API for the System tab, e.g. `https://xeon.<tailnet>.ts.net:8768` |
| `--cockpit-url` | Cockpit, for the System tab's links (default: the admin API's host, port 9090) |
| `--public-url` | This dashboard's own address (`https://rom-jetson.<tailnet>.ts.net:8443`): the Origin it uses to ask the xeon's admin API about alerts and the unlock |
| `--state-dir` | Where alert keys and devices are kept (e.g. `/var/lib/xeon-bmc`); alerts are off without it |
| `--demo` | Simulated data |

## Run it on the Jetson (always on, over Tailscale)

The BMC is cabled to the Jetson (Jetson Ethernet `192.168.137.2/24`, no gateway; BMC
static `192.168.137.50`). Only the Jetson can reach it.

1. **Read-only BMC user** (once, on the xeon, in-band, no BMC password needed):
   ```bash
   sudo ipmitool user set name 3 dashboard
    sudo ipmitool user set password 3 'Your-Pass1' 20   # leading space: not saved in history
   sudo ipmitool user priv 3 2 1                         # 2 = User = Redfish read-only
   sudo ipmitool channel setaccess 1 3 callin=on ipmi=on link=on privilege=2
   sudo ipmitool user enable 3
   ```
   This firmware rejects simple passwords with "Invalid data field in request": use
   8 to 16 characters with upper, lower, a digit and a symbol, and the `20` size.
2. **Install** (copy the repo to the Jetson, then):
   ```bash
   cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh
   ```
   It asks for the `dashboard` password once (hidden) and keeps it in
   `/etc/xeon-bmc/bmc-password` (root only). The service runs sandboxed with
   systemd `DynamicUser` and gets the password through `LoadCredential`.
3. Open `https://<jetson>.<tailnet>.ts.net:8443/` from any tailnet device.
4. On a phone, add it to the home screen so it opens like an app (full screen, its own icon,
   tabs along the bottom). iPhone: Safari, Share, Add to Home Screen. Android: Chrome menu,
   Add to Home screen (or Install app).

Update: copy the new files and re-run the script. Change the password:
`sudo RESET_PASSWORD=1 ./deploy/install-jetson.sh`. Logs: `journalctl -u xeon-bmc -f`.
Troubleshoot the account without printing the password:
`sudo python3 /opt/xeon-bmc/xeon_bmc.py --host 192.168.137.50 --user dashboard --password-file /etc/xeon-bmc/bmc-password --check`

### From WSL on Windows

Demo mode works out of the box: run it in WSL and open <http://127.0.0.1:8765> in your
Windows browser.

## Host agent (task manager)

`agent/xeon_agent.py` runs on the xeon itself and reports what the OS sees, which the
BMC cannot: CPU use per logical CPU and per socket, clock speed, load, memory and swap,
NUMA nodes (DRAM nodes with CPUs, and Optane PMem nodes without CPUs when the PMem is
onlined as system RAM), disk and network throughput, filesystem usage, and the top 12
processes by CPU. It reads `/proc` and `/sys` every 2 seconds (standard library only) and
serves the latest snapshot as JSON. Every 30 seconds `agent/xeon_net.py` also checks the
network: 4 pings each to the router (the default gateway) and to 1.1.1.1 (9.9.9.9 if that
fails), the link counters, and Tailscale's own status over its local socket. Every 10 minutes
(every 30 seconds while one fails) it looks up example.com and two ad domains through the
router and through Tailscale's resolver (100.100.100.100); not more often, because those
lookups show up in AdGuard's stats. None of it needs a login.

```bash
python3 agent/xeon_agent.py            # then: curl http://127.0.0.1:8766/api/host
```

| Option | Meaning |
|---|---|
| `--port` | Local port (default 8766) |
| `--interval` | Sample interval in seconds (default 2) |
| `--net-interval` | Seconds between network checks (default 30, `0` turns them off) |
| `--allow-host` | Extra Host name to accept, e.g. the Tailscale name (repeatable) |

Install on the xeon (copy the repo there first):

```bash
cd ~/xeon-bmc && sudo ./deploy/install-xeon-agent.sh
```

It copies the agent to `/opt/xeon-bmc`, writes `/etc/xeon-agent/config` with the
xeon's Tailscale name, starts the sandboxed `xeon-agent` service (systemd
`DynamicUser`; its traffic may only reach loopback, the private ranges, 1.1.1.1, 9.9.9.9 and
100.100.100.100), and publishes it with
`tailscale serve --https=8766`, so the dashboard reaches it at
`https://<xeon>.<tailnet>.ts.net:8766/api/host`. Logs: `journalctl -u xeon-agent -f`.

- **Read-only.** It only reads `/proc` and `/sys`, pings and looks up names. It cannot kill,
  renice or change anything, and it has no other endpoints.
- **Tailnet only.** It listens on `127.0.0.1`, answers only `localhost` or names given
  with `--allow-host`, and is published with `tailscale serve` (never Funnel).
- Process names and owners are visible to anyone on the tailnet who can reach
  the URL, so keep the tailnet ACLs tight.

## Admin API (System tab)

`agent/xeon_admin.py` runs on the xeon as the user `xeon-admin`, which can read services,
updates and the journal but change nothing. Changes go through one root helper,
`/usr/local/sbin/xeon-admin-helper`, which sudo lets only `xeon-admin` run and which checks
every argument itself. It listens only on a Unix socket and answers only `tailscaled` (the
kernel reports the connecting user), the dashboard's Origin, your Tailscale login and an
allowed Host, plus CORS. Reading needs nothing more; every change needs your
password first (one unlock lasts 15 minutes from its last use, like sudo). Install on the
xeon, then re-run the Jetson installer:

### Router (GL.iNet Slate 7)

The System tab's Router section runs the home router from anywhere on the tailnet: connected
devices (allow or block their internet on the router's allow list, rename them), Wi-Fi (each
network on or off, change its name or password, show its password), AdGuard Home (on or off,
"always block" and "never block" domains, block lists, the most blocked domains), the
router's Tailscale settings (on, sharing the home network, exit node, upstream network),
firmware updates and a restart.

- Only the root helper talks to the router (`agent/xeon_router.py`, installed root-only in
  `/usr/local/lib/xeon-admin`). It signs in with the router's admin password from
  `/etc/xeon-admin/router-password` (root, 0600), which the installer asks for; the web
  service can't read it.
- Reading needs no unlock; every change does, like the rest of the tab. Restart and firmware
  updates also need typing "router".
- The page never gets a Wi-Fi password unless you ask for one (after the unlock), and then
  shows it for a minute. Wi-Fi names and passwords are never logged.
- It refuses to block the xeon itself or the device the router is managed from, so it can't
  cut off the dashboard.
- The router's self-signed certificate is pinned on first use
  (`/etc/xeon-admin/router-cert-sha256`). If it changes (a reset), the page says so and offers
  to trust the new one, after the unlock.

```bash
cd ~/xeon-bmc && sudo ./deploy/install-xeon-admin.sh     # on the xeon (ends with self-checks)
cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh        # on the Jetson
```

Every change is logged with who asked: `journalctl -u xeon-admin`. Remove it with
`sudo ./deploy/install-xeon-admin.sh --uninstall`. Design, rules and open questions:
[docs/system-tab.md](docs/system-tab.md). Local testing: `python3 agent/xeon_admin.py --dev
--port 8768 --allow-origin http://127.0.0.1:8765` (reads this machine, changes are simulated,
the password is `dev`), then the dashboard with `--admin-url http://127.0.0.1:8768
--public-url http://127.0.0.1:8765`.

## Alerts

The dashboard on the Jetson sends notifications to the installed app (Web Push) when
something needs you: the xeon turns off or stops answering, the BMC can't be reached, a
temperature stays above its warning line, the BMC logs a warning or critical event, a service
fails, security updates are waiting (at most once a day), a restart is needed, or an update
job finishes. Turn them on per device in Settings, Alerts. On an iPhone that works only in the
Home Screen app (Share, Add to Home Screen; iOS 16.4 or newer).

Messages are encrypted for each device (RFC 8291) and signed with the dashboard's own key
(VAPID); Apple's, Google's or Mozilla's push service delivers them and can't read them. It
needs `python3-cryptography` (the Jetson installer adds it if missing) and `--state-dir`
(the installer uses `/var/lib/xeon-bmc`). With `--admin-url` and `--public-url` it also reads
the xeon's services and updates.

## Machine controls

Off unless the dashboard runs with `--enable-controls` (the Jetson installer turns it on;
`ENABLE_CONTROLS=0` turns it off). The BMC account needs Operator privilege for them:

```bash
sudo ipmitool user priv 3 3 1
sudo ipmitool channel setaccess 1 3 callin=on ipmi=on link=on privilege=3
```

Only Tailscale logins passed with `--control-user` may run them (the installer fills in
yours). `tailscale serve` sets the `Tailscale-User-Login` header itself, so other tailnet
devices or scripts can't fake it. Polling asks the BMC for User privilege only; Operator is
requested just for an action you confirmed (the account itself still holds Operator). Destructive actions (shutdown, reset, power cycle, force off) make you type
`xeon`, and with the System tab installed they also need your password: the xeon gives the page
a one-time pass for that action, which the dashboard checks with the xeon. Hard reset and Power
cycle go ahead without it only when the xeon has provably stopped answering (admin API down,
host agent silent for a minute, BMC power on): that's when a reset is needed, and a stuck OS
can't check a password. Every action is logged with the Tailscale user who clicked it
(`journalctl -u xeon-bmc`). There is no fan-mode button: Supermicro only lets Administrator
change it, so use the BMC web page (Configuration, Fan Mode), or `sudo ipmitool raw 0x30 0x45 0x01 <mode>`
on the xeon itself.

## Safety

- **Read-only by default.** Polling only reads. Power, reset and identify controls exist only with `--enable-controls`, each behind a confirmation. It never changes BMC settings or clears logs.
- **The System tab changes the OS** (services, updates, restart) through one root helper with a
  fixed list of actions, behind the admin API's locks, and only after your password.
- **Local only.** The helper listens on `127.0.0.1` and only answers requests for
  `localhost`, `127.0.0.1` or names passed with `--allow-host` (blocks DNS rebinding).
  Never put a BMC on the public internet. For remote access, use Tailscale.
- **No secrets in the repo.** The password comes from a prompt, `BMC_PASSWORD`, or (on
  the Jetson) a root-only systemd credential. Use a read-only BMC user so a leak can't
  power anything off.
- Supermicro BMCs ship a self-signed certificate, so certificate checks are skipped
  for the BMC unless you pass `--ca-cert`. Use it on a network you trust.

## Known limits

- **Power draw** needs a PMBus server PSU. With a normal ATX PSU it shows "n/a".
- **POST code** uses Supermicro's Redfish `Managers/1/Snooping` endpoint, which needs
  the paid DCMS/OOB license on this board. With the default IPMI source the card says so.
- **Redfish** in general is license-gated here (see Data sources).
- The boot-stage hint is approximate. Check the board manual's POST code table.

## License

MIT
