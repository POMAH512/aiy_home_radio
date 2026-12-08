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

    # Access Point settings. Реальные SSID и пароль задаются на устройстве
    # переменными окружения RADIO_AP_SSID / RADIO_AP_PASSWORD (или правкой
    # этого файла при развёртывании). В git значения не хранятся.
    "ap_settings": {
        "ip": "192.168.4.1/24",
        "dhcp_range": "192.168.4.2,192.168.4.100,255.255.255.0,24h",
        "ssid": os.environ.get("RADIO_AP_SSID", "ChangeMe-SSID"),
        "password": os.environ.get("RADIO_AP_PASSWORD", "change-me-please"),  # 8+ символов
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
    """Create one-time backups of the original network configs.

    ВАЖНО: ``dhcpcd.conf`` не бэкапим, если он уже в AP-режиме (наш же
    сгенерированный файл с ``denyinterfaces wlan0``): иначе «оригиналом»
    станет AP-конфиг, и клиентский режим восстановит сам себя (11.11.2026
    Pi после переноса без кабеля не поднял Wi-Fi именно по этой причине).
    """
    backup_path = Path(CONFIG["backup_dir"])
    backup_path.mkdir(parents=True, exist_ok=True)

    dhcpcd_path = Path(CONFIG["dhcpcd_conf"])
    dhcpcd_is_ours = False
    try:
        dhcpcd_is_ours = "denyinterfaces wlan0" in dhcpcd_path.read_text()
    except OSError:
        pass

    for src, dst in (
        (CONFIG["dhcpcd_conf"], "dhcpcd.conf.backup"),
        (CONFIG["wpa_supplicant_conf"], "wpa_supplicant.conf.backup"),
    ):
        if dst == "dhcpcd.conf.backup" and dhcpcd_is_ours:
            log("[backup] dhcpcd.conf в AP-режиме — копию не делаю")
            continue
        dst_path = backup_path / dst
        if not dst_path.exists() and Path(src).exists():
            shutil.copy(src, str(dst_path))
            log(f"[backup] {dst}")


#: dhcpcd.conf для клиентского режима. Генерируем сами, а не восстанавливаем
#: из бэкапа: бэкап может оказаться AP-конфигом (см. init_backups).
CLIENT_DHCPCD_CONF = """\
# Сгенерировано wifi_switcher.py: клиентский режим Wi-Fi.
# (AP-режим пишет свой файл с denyinterfaces wlan0 — не путать.)
hostname
clientid
persistent
option rapid_commit
option domain_name_servers, domain_name, domain_search
interface eth0
interface wlan0
"""


def _wlan0_ipv4(timeout=30.0):
    """IPv4 на wlan0 или None (ждём до timeout секунд)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = subprocess.run(["ip", "-4", "-o", "addr", "show", "wlan0"],
                                 capture_output=True, text=True).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        for token in out.split():
            if token.count(".") == 3 and token[0].isdigit():
                return token.split("/")[0]
        time.sleep(2)
    return None



def set_client_mode():
    """Switch wlan0 into Wi-Fi client mode."""
    log("[mode] -> client")
    try:
        run(["systemctl", "stop", "hostapd", "dnsmasq"], check=False)
        run(["pkill", "hostapd"], check=False)
        run(["pkill", "dnsmasq"], check=False)
        time.sleep(2)

        backup_path = Path(CONFIG["backup_dir"])
        # dhcpcd.conf пишем сами: бэкап мог быть снят в AP-режиме.
        Path(CONFIG["dhcpcd_conf"]).write_text(CLIENT_DHCPCD_CONF)
        if (backup_path / "wpa_supplicant.conf.backup").exists():
            shutil.copy(backup_path / "wpa_supplicant.conf.backup",
                        CONFIG["wpa_supplicant_conf"])

        run(["systemctl", "restart", "dhcpcd"], check=True)
        run(["systemctl", "start", "wpa_supplicant"], check=True)

        address = _wlan0_ipv4(timeout=30)
        if address:
            log(f"[mode] client active, wlan0={address}")
            return True
        log("[mode] client active, но IPv4 на wlan0 не появился за 30 с")
        return False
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
            "dhcp-option=6,192.168.4.1\n"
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
        # txpower не критичен: если iw нет — режим AP всё равно рабочий.
        # ВАЖНО: у пользователя pi /usr/sbin и /sbin не в PATH, поэтому
        # вызываем по абсолютному пути (иначе FileNotFoundError).
        iw_bin = "/sbin/iw" if os.path.exists("/sbin/iw") else "/usr/sbin/iw"
        run([iw_bin, "dev", "wlan0", "set", "txpower", "fixed", "10"], check=False)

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
