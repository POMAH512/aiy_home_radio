# Network tools (Raspberry Pi radio)

Fixed versions of the legacy Raspberry-Pi Wi-Fi/network scripts. Python 3
standard library only - no pip dependencies.

| File | Purpose |
|------|---------|
| `wifi_switcher.py` | Switch `wlan0` between **client** and **AP** mode. |
| `inetmonitor.py`   | Supervises the uplink and switches the mode automatically. |

## Install location

These scripts are designed to run from `/home/pi/radio/tools/network/`:

```
/home/pi/radio/tools/network/wifi_switcher.py
/home/pi/radio/tools/network/inetmonitor.py
```

Backups of the original system network configs live in
`/home/pi/radio/data/net-conf/` (the legacy `internet_radio` deployment path is
**not** used anywhere).

## IMPORTANT: change the AP credentials

`wifi_switcher.py` ships with placeholder Access-Point credentials in its
top-level `CONFIG["ap_settings"]` section. **Change these before deploying**:

- `ssid` - the broadcast network name (default `RadioAP`)
- `password` - the WPA2 passphrase, 8+ chars (default `ChangeMe12345`)
- `channel` - Wi-Fi channel (default `7`)

## Usage

Both scripts must run as **root**:

```bash
sudo python3 /home/pi/radio/tools/network/wifi_switcher.py client
sudo python3 /home/pi/radio/tools/network/wifi_switcher.py ap

sudo python3 /home/pi/radio/tools/network/inetmonitor.py
```

`inetmonitor.py` locates the switcher via the `RADIO_WIFI_SWITCHER`
environment variable, defaulting to
`/home/pi/radio/tools/network/wifi_switcher.py`:

```bash
sudo RADIO_WIFI_SWITCHER=/path/to/wifi_switcher.py python3 inetmonitor.py
```

## Behavior

`inetmonitor.py` loops every 10 s:

- If `usb0` or `eth0` has internet → `wlan0` must be in **AP** mode (and NAT is
  configured for that uplink).
- Otherwise → `wlan0` must be in **client** mode.

To avoid flapping, the mode is switched only after the desired mode differs from
the current one for `REQ_CHECKS = 2` consecutive checks.

## Fixes vs the legacy scripts

1. **Paths** - no references to the legacy `internet_radio` deployment path.
   Backups go to `/home/pi/radio/data/net-conf`; the monitor points at the
   installed switcher `/home/pi/radio/tools/network/wifi_switcher.py` (override
   with `RADIO_WIFI_SWITCHER`).
2. **Non-destructive firewall** - the `iptables -t nat -F` / `iptables -F` full
   table flushes are gone. NAT/FORWARD rules live in dedicated chains
   `RADIO_NAT` (nat table) and `RADIO_FWD` (filter table). Only those chains are
   flushed and re-populated; the `POSTROUTING`/`FORWARD` jump rules are added
   only if missing (`iptables -C` check), so repeated runs neither stack
   duplicates nor wipe unrelated firewall rules.
3. **Persistent forwarding** - IPv4 forwarding is written to
   `/etc/sysctl.d/99-radio-forward.conf` and applied with
   `sysctl -w net.ipv4.ip_forward=1` (not just echoed into `/proc`).
4. **Anti-flap / hysteresis** - switching happens only after 2 consecutive
   identical decisions instead of every 10 s.
5. **Concise output** - debug spam removed; only short status lines are printed.
6. **Config section** - AP SSID/password/channel are grouped in `CONFIG` (change
   them before use).
