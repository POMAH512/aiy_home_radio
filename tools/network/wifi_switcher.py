#!/usr/bin/env python3
"""Wi-Fi mode switcher for the Raspberry Pi radio.

Switches wlan0 between:
  * client mode  -- normal Wi-Fi client (connects to a known network);
  * ap mode      -- Access Point, sharing an uplink (usb0/eth0) with NAT.

Python 3 standard library only, no external dependencies.
Run as root:  sudo python3 wifi_switcher.py {client|ap}
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# CONFIG  --  CHANGE THE AP CREDENTIALS BELOW BEFORE DEPLOYING.
# The default SSID/password are placeholders; pick your own values.
# ---------------------------------------------------------------------------
CONFIG = {
    # Directory for backups of the original system network configs.
    "backup_dir": "/home/pi/radio/data/net-conf",

    "dhcpcd_conf": "/etc/dhcpcd.conf",
    "wpa_supplicant_conf": "/etc/wpa_supplicant/wpa_supplicant.conf",
    "dnsmasq_conf": "/etc/dnsmasq.conf",
    "hostapd_conf": "/etc/hostapd/hostapd.conf",

    # Access Point settings -- CHANGE THESE.
    "ap_settings": {
        "ip": "192.168.4.1/24",
        "dhcp_range": "192.168.4.2,192.168.4.100,255.255.255.0,24h",
        "ssid": "RadioAP",           # <-- change me
        "password": "ChangeMe12345",  # <-- change me (8+ chars)
        "channel": "7",
    },
}


def log(msg):
    print(msg, flush=True)


def check_root():
    if os.geteuid() != 0:
        log(f"ERROR: root required (current UID: {os.geteuid()}).")
        log("       Run with sudo: sudo python3 wifi_switcher.py {client|ap}")
        sys.exit(1)


def run(cmd, check=False):
    """Run a command quietly; return True on success."""
    try:
        subprocess.run(cmd, check=check,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def init_backups():
    """Create one-time backups of the original network configs."""
    backup_path = Path(CONFIG["backup_dir"])
    backup_path.mkdir(parents=True, exist_ok=True)

    for src, dst in (
        (CONFIG["dhcpcd_conf"], "dhcpcd.conf.backup"),
        (CONFIG["wpa_supplicant_conf"], "wpa_supplicant.conf.backup"),
    ):
        dst_path = backup_path / dst
        if not dst_path.exists() and Path(src).exists():
            shutil.copy(src, str(dst_path))
            log(f"[backup] {dst}")


def set_client_mode():
    """Switch wlan0 into Wi-Fi client mode."""
    log("[mode] -> client")
    try:
        run(["systemctl", "stop", "hostapd", "dnsmasq"], check=False)
        run(["pkill", "hostapd"], check=False)
        run(["pkill", "dnsmasq"], check=False)
        time.sleep(2)

        backup_path = Path(CONFIG["backup_dir"])
        if (backup_path / "dhcpcd.conf.backup").exists():
            shutil.copy(backup_path / "dhcpcd.conf.backup", CONFIG["dhcpcd_conf"])
        if (backup_path / "wpa_supplicant.conf.backup").exists():
            shutil.copy(backup_path / "wpa_supplicant.conf.backup",
                        CONFIG["wpa_supplicant_conf"])

        run(["systemctl", "restart", "dhcpcd"], check=True)
        run(["systemctl", "start", "wpa_supplicant"], check=True)
        time.sleep(3)
        log("[mode] client active")
        return True
    except Exception as e:  # noqa: BLE001 - report and continue
        log(f"[mode] client switch failed: {e}")
        return False


def set_ap_mode():
    """Switch wlan0 into Access Point mode."""
    log("[mode] -> ap")
    ap = CONFIG["ap_settings"]
    try:
        run(["systemctl", "stop", "wpa_supplicant"], check=False)
        run(["pkill", "wpa_supplicant"], check=False)
        time.sleep(2)

        Path(CONFIG["dhcpcd_conf"]).write_text(
            "interface wlan0\n"
            f"static ip_address={ap['ip']}\n"
            "nohook wpa_supplicant\n"
            "denyinterfaces wlan0\n"
        )

        Path(CONFIG["dnsmasq_conf"]).write_text(
            "interface=wlan0\n"
            f"dhcp-range={ap['dhcp_range']}\n"
            "server=8.8.8.8\n"
            "server=8.8.4.4\n"
            "dhcp-option=3,192.168.4.1\n"
            "dhcp-option=6,8.8.8.8\n"
        )

        Path(CONFIG["hostapd_conf"]).write_text(
            "interface=wlan0\n"
            "driver=nl80211\n"
            f"ssid={ap['ssid']}\n"
            "hw_mode=g\n"
            f"channel={ap['channel']}\n"
            "wmm_enabled=0\n"
            "macaddr_acl=0\n"
            "auth_algs=1\n"
            "ignore_broadcast_ssid=0\n"
            "wpa=2\n"
            f"wpa_passphrase={ap['password']}\n"
            "wpa_key_mgmt=WPA-PSK\n"
            "wpa_pairwise=TKIP\n"
            "rsn_pairwise=CCMP\n"
        )

        run(["systemctl", "unmask", "hostapd"], check=True)
        run(["systemctl", "restart", "dhcpcd"], check=True)
        time.sleep(2)
        run(["systemctl", "restart", "hostapd"], check=True)
        run(["systemctl", "restart", "dnsmasq"], check=True)
        run(["iw", "dev", "wlan0", "set", "txpower", "fixed", "10"], check=True)

        log("[mode] ap active")
        return True
    except Exception as e:  # noqa: BLE001 - report and continue
        log(f"[mode] ap switch failed: {e}")
        return False


def main():
    check_root()
    init_backups()

    parser = argparse.ArgumentParser(description="Switch wlan0 mode (client/ap).")
    parser.add_argument("mode", choices=["client", "ap"], help="target mode")
    args = parser.parse_args()

    if args.mode == "client":
        success = set_client_mode()
    else:
        success = set_ap_mode()

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
