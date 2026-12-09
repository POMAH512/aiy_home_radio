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
MSS_CHAIN = "RADIO_MSS"      # in the mangle table (TCP MSS clamping)

FORWARD_CONF = "/etc/sysctl.d/99-radio-forward.conf"

CHECK_INTERVAL = 10   # seconds between full checks
REQ_CHECKS = 2        # consecutive identical checks required to switch mode
# 12.11-13.11.2026: after AP mode the reverse switch sometimes ends with wlan0
# up but not associated (no IPv4), and the loop then saw desired==current==client
# and did nothing forever - the device stayed offline until a reboot.
CLIENT_FAIL_CHECKS = 6      # ~60 s without IPv4 before re-running the switcher
CLIENT_RETRY_COOLDOWN = 180  # never re-run the client switcher more often than this
# Ping IP literals first. 12.11.2026: with a USB-tethered phone as the uplink,
# `ping yandex.ru` failed (name resolution through the tether) while the
# interface had working internet, so AP mode never came up.
PING_TARGETS = ("1.1.1.1", "77.88.8.8", "yandex.ru")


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

        # MSS clamping: без него через AP не открываются HTTPS-страницы,
        # если uplink с MTU < 1500 (PPPoE). 11.11.2026 - «нет интернета» через AP.
        ensure_chain("mangle", MSS_CHAIN)
        _iptables("-F", MSS_CHAIN, table="mangle")
        _iptables("-A", MSS_CHAIN, "-p", "tcp", "--tcp-flags", "SYN,RST", "SYN",
                  "-j", "TCPMSS", "--clamp-mss-to-pmtu", table="mangle")
        if not have_rule("mangle", "FORWARD", "-j", MSS_CHAIN):
            _iptables("-A", "FORWARD", "-j", MSS_CHAIN, table="mangle")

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
    """True if `interface` can reach one of PING_TARGETS (3 attempts each)."""
    for target in PING_TARGETS:
        for _ in range(3):
            try:
                result = subprocess.run(
                    ["ping", "-I", interface, "-c", "1", "-W", "2", target],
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


def nat_ok(internet_interface):
    """True if all NAT/FORWARD/MSS rules for the AP are in place."""
    checks = [
        have_rule("nat", "POSTROUTING", "-j", NAT_CHAIN),
        have_rule("filter", "FORWARD", "-j", FWD_CHAIN),
        have_rule("mangle", "FORWARD", "-j", MSS_CHAIN),
        have_rule("nat", NAT_CHAIN, "-o", internet_interface, "-j", "MASQUERADE"),
        have_rule("filter", FWD_CHAIN, "-i", AP_INTERFACE, "-o", internet_interface,
                  "-j", "ACCEPT"),
        have_rule("mangle", MSS_CHAIN, "-p", "tcp", "--tcp-flags", "SYN,RST", "SYN",
                  "-j", "TCPMSS", "--clamp-mss-to-pmtu"),
    ]
    return all(checks)


def _wlan0_has_ipv4():
    """True if wlan0 currently holds an IPv4 address."""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", AP_INTERFACE],
                             capture_output=True, text=True).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # не мешаем, если ip недоступен
    return "inet " in out


def monitor_interfaces():
    log("start monitor: usb0/eth0 -> AP, otherwise -> client")
    pending_mode = None
    pending_count = 0
    last_state = None
    client_fail = 0
    last_client_retry = 0.0

    while True:
        desired, uplink = decide()
        current = get_current_wifi_mode()
        state = (desired, current, uplink)
        if state != last_state:
            log(f"[check] desired={desired} current={current}"
                + (f" uplink={uplink}" if uplink else ""))
            last_state = state

        if desired == current:
            pending_mode, pending_count = None, 0
            # Саморемонт: если правила NAT/MSS пропали (перезагрузка, ручной
            # flush, порядок старта), возвращаем их на месте, не меняя режим.
            if current == "ap" and uplink and not nat_ok(uplink):
                log("[nat] правила пропали - восстанавливаю")
                setup_nat(uplink)
            elif current == "client" and not _wlan0_has_ipv4():
                client_fail += 1
                if (client_fail >= CLIENT_FAIL_CHECKS
                        and time.time() - last_client_retry > CLIENT_RETRY_COOLDOWN):
                    log("[heal] клиентский режим без IPv4 - повторяю переключение")
                    switch_wifi_mode("client")
                    last_client_retry = time.time()
                    client_fail = 0
            else:
                client_fail = 0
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
