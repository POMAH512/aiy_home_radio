#!/usr/bin/env python3
"""Internet monitor / Wi-Fi mode supervisor for the Raspberry Pi radio.

Behavior (unchanged from legacy):
  * if the uplink (usb0 or eth0) has internet  -> wlan0 must be in AP mode;
  * otherwise                                 -> wlan0 must be in client mode.

Fixes vs the legacy script:
  * uses a dedicated NAT/FORWARD iptables chains, never flushes whole tables;
  * MASQUERADE/FORWARD rules and jump rules are idempotent;
  * IPv4 forwarding is persisted via /etc/sysctl.d;
  * mode is switched only after REQ_CHECKS consecutive identical decisions
    (anti-flap / hysteresis).

Python 3 standard library only. Run as root.
"""
import os
import subprocess
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
# Path to the installed switcher; overridable via the RADIO_WIFI_SWITCHER env.
WIFI_SWITCHER_SCRIPT = os.environ.get(
    "RADIO_WIFI_SWITCHER",
    "/home/pi/radio/tools/network/wifi_switcher.py",
)

UPLINK_CANDIDATES = ("usb0", "eth0")
AP_INTERFACE = "wlan0"

# Dedicated chains so unrelated firewall rules are never touched.
NAT_CHAIN = "RADIO_NAT"      # in the nat table
FWD_CHAIN = "RADIO_FWD"      # in the filter table

FORWARD_CONF = "/etc/sysctl.d/99-radio-forward.conf"

CHECK_INTERVAL = 10   # seconds between full checks
REQ_CHECKS = 2        # consecutive identical checks required to switch mode
PING_TARGET = "yandex.ru"


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# iptables helpers
# ---------------------------------------------------------------------------
def _iptables(*args, table=None, check=False):
    cmd = ["iptables"]
    if table:
        cmd += ["-t", table]
    cmd += list(args)
    return subprocess.run(cmd, check=check,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def chain_exists(table, chain):
    return _iptables("-n", "-L", chain, table=table).returncode == 0


def ensure_chain(table, chain):
    """Create the dedicated chain if it does not exist yet."""
    if not chain_exists(table, chain):
        _iptables("-N", chain, table=table)


def have_rule(table, chain, *spec):
    """True if the rule already exists (iptables -C)."""
    return _iptables("-C", chain, *spec, table=table).returncode == 0


def enable_ip_forward():
    """Persist IPv4 forwarding in /etc/sysctl.d and apply it now."""
    desired = "net.ipv4.ip_forward=1\n"
    conf = Path(FORWARD_CONF)
    try:
        if not conf.exists() or conf.read_text() != desired:
            conf.write_text(desired)
            log(f"[sysctl] wrote {FORWARD_CONF}")
    except OSError as e:
        log(f"[sysctl] cannot write {FORWARD_CONF}: {e}")

    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"],
                   check=False, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def setup_nat(internet_interface):
    """Idempotently configure NAT for the AP using dedicated chains only.

    Only NAT_CHAIN and FWD_CHAIN are flushed and re-populated; the rest of the
    firewall is left untouched. Jump rules from POSTROUTING/FORWARD are added
    only if missing.
    """
    log(f"[nat] configuring for {internet_interface}")
    try:
        enable_ip_forward()

        # Make sure our dedicated chains exist (in both tables).
        ensure_chain("nat", NAT_CHAIN)
        ensure_chain("filter", FWD_CHAIN)

        # Flush ONLY the dedicated chains -- never the whole table.
        _iptables("-F", NAT_CHAIN, table="nat")
        _iptables("-F", FWD_CHAIN, table="filter")

        # Re-populate the dedicated chains.
        _iptables("-A", NAT_CHAIN, "-o", internet_interface, "-j", "MASQUERADE",
                  table="nat")
        _iptables("-A", FWD_CHAIN, "-i", AP_INTERFACE, "-o", internet_interface,
                  "-j", "ACCEPT", table="filter")
        _iptables("-A", FWD_CHAIN, "-i", internet_interface, "-o", AP_INTERFACE,
                  "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT",
                  table="filter")

        # Jump rules: add once, never duplicate.
        if not have_rule("nat", "POSTROUTING", "-j", NAT_CHAIN):
            _iptables("-A", "POSTROUTING", "-j", NAT_CHAIN, table="nat")
        if not have_rule("filter", "FORWARD", "-j", FWD_CHAIN):
            _iptables("-A", "FORWARD", "-j", FWD_CHAIN, table="filter")

        log(f"[nat] ready for {internet_interface}")
        return True
    except Exception as e:  # noqa: BLE001 - report and continue
        log(f"[nat] failed: {e}")
        return False


# ---------------------------------------------------------------------------
# mode detection
# ---------------------------------------------------------------------------
def _is_active(service):
    result = subprocess.run(["systemctl", "is-active", service],
                            capture_output=True, text=True)
    return result.stdout.strip() == "active"


def get_current_wifi_mode():
    """Return 'ap', 'client' or 'unknown'."""
    try:
        if _is_active("hostapd"):
            return "ap"
        if _is_active("wpa_supplicant"):
            return "client"
        return "unknown"
    except Exception as e:  # noqa: BLE001
        log(f"[mode] detect failed: {e}")
        return "unknown"


# ---------------------------------------------------------------------------
# internet check
# ---------------------------------------------------------------------------
def interface_has_internet(interface):
    """True if `interface` can reach PING_TARGET (up to 3 attempts)."""
    for _ in range(3):
        try:
            result = subprocess.run(
                ["ping", "-I", interface, "-c", "1", "-W", "2", PING_TARGET],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue
        if result.returncode == 0:
            return True
    return False


# ---------------------------------------------------------------------------
# switching
# ---------------------------------------------------------------------------
def switch_wifi_mode(mode, internet_interface=None):
    """Invoke the switcher and configure NAT when entering AP mode."""
    log(f"[switch] -> {mode}")
    try:
        result = subprocess.run(
            ["python3", WIFI_SWITCHER_SCRIPT, mode],
            capture_output=True, text=True, check=True,
        )
        if result.stdout:
            for line in result.stdout.strip().splitlines():
                log(f"  [switcher] {line}")

        if mode == "ap" and internet_interface:
            setup_nat(internet_interface)
        return True
    except subprocess.CalledProcessError as e:
        log(f"[switch] failed: {e}")
        if e.stderr:
            log(f"[switch] stderr: {e.stderr.strip()}")
        return False
    except FileNotFoundError:
        log(f"[switch] switcher not found: {WIFI_SWITCHER_SCRIPT}")
        return False


# ---------------------------------------------------------------------------
# main loop
# ---------------------------------------------------------------------------
def decide():
    """Return (desired_mode, internet_interface)."""
    for iface in UPLINK_CANDIDATES:
        if interface_has_internet(iface):
            return "ap", iface
    return "client", None


def monitor_interfaces():
    log("start monitor: usb0/eth0 -> AP, otherwise -> client")
    pending_mode = None
    pending_count = 0

    while True:
        desired, uplink = decide()
        current = get_current_wifi_mode()
        log(f"[check] desired={desired} current={current}"
            + (f" uplink={uplink}" if uplink else ""))

        if desired == current:
            pending_mode, pending_count = None, 0
        else:
            if desired == pending_mode:
                pending_count += 1
            else:
                pending_mode, pending_count = desired, 1

            if pending_count >= REQ_CHECKS:
                switch_wifi_mode(desired, uplink)
                pending_mode, pending_count = None, 0
            else:
                log(f"[wait] {desired} {pending_count}/{REQ_CHECKS}")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        monitor_interfaces()
    except KeyboardInterrupt:
        log("monitor stopped")
