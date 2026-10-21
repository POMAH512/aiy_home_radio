#!/bin/sh
# Install (or update) the AIY radio on a fresh Raspberry Pi OS.
#
#   ./deploy/install.sh                     # user services only
#   ./deploy/install.sh --with-inetmonitor  # + root Wi-Fi supervisor
#
# The script is idempotent: re-running it upgrades the venv dependencies and
# rewrites the systemd units. Python 3.9 runtime, POSIX sh.
set -eu

usage() {
    cat <<'EOF'
Usage: deploy/install.sh [--with-inetmonitor]

Installs system packages, creates .venv, installs requirements.txt,
generates config.yaml from config.example.yaml (if missing) and installs
the systemd --user units.

Options:
  --with-inetmonitor   also install/enable radio-inetmonitor.service
                       as a system unit (requires root; needs sudo)
  -h, --help           show this help
EOF
}

WITH_INETMONITOR=0
for arg in "$@"; do
    case "$arg" in
        --with-inetmonitor) WITH_INETMONITOR=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "error: unknown argument: $arg" >&2
            usage >&2
            exit 2
            ;;
    esac
done

# User units must belong to the interactive desktop user (usually 'pi').
if [ "$(id -u)" -eq 0 ]; then
    echo "error: run as the regular user (e.g. pi), not as root." >&2
    echo "       systemd --user services are bound to that user." >&2
    exit 1
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
VENV_DIR="$ROOT_DIR/.venv"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
else
    SUDO=""
    echo "warning: 'sudo' not found; system packages must already be installed." >&2
fi

# --- system packages ------------------------------------------------------
if command -v apt-get >/dev/null 2>&1; then
    echo "==> Installing system packages"
    $SUDO apt-get update
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        mpd mpc ffmpeg pulseaudio pulseaudio-utils alsa-utils python3-venv git
else
    echo "warning: apt-get not found; skipping system packages." >&2
fi

# --- directories ----------------------------------------------------------
echo "==> Creating data directories"
mkdir -p "$ROOT_DIR/data/logs" "$ROOT_DIR/data/schedule" \
         "$ROOT_DIR/library" "$ROOT_DIR/downloads" "$UNIT_DIR"

# --- python venv ----------------------------------------------------------
echo "==> Setting up Python virtualenv"
if [ ! -x "$VENV_DIR/bin/python" ]; then
    python3 -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/python" -m pip install --upgrade -r "$ROOT_DIR/requirements.txt"

# --- config ---------------------------------------------------------------
if [ ! -f "$ROOT_DIR/config.yaml" ]; then
    echo "==> Creating config.yaml from config.example.yaml"
    cp "$ROOT_DIR/config.example.yaml" "$ROOT_DIR/config.yaml"
    chmod 600 "$ROOT_DIR/config.yaml"
else
    echo "==> Keeping existing config.yaml"
fi

# Seed the editable station list on a fresh install (data/ is gitignored).
if [ ! -f "$ROOT_DIR/data/stations.txt" ] && [ -f "$ROOT_DIR/stations.example.txt" ]; then
    cp "$ROOT_DIR/stations.example.txt" "$ROOT_DIR/data/stations.txt"
fi

# --- systemd units --------------------------------------------------------
# The shipped units and mpd.conf assume /home/pi/radio. Rewrite that prefix
# so the checkout can live anywhere (e.g. /home/pi/aiy-radio).
echo "==> Installing systemd units"
if [ "$ROOT_DIR" = "/home/pi/radio" ]; then
    MPD_CONF="$ROOT_DIR/deploy/mpd.conf"
else
    # MPD config pins absolute music/cache paths, so render a copy.
    MPD_CONF="$ROOT_DIR/data/mpd.conf"
    sed -e "s|/home/pi/radio|$ROOT_DIR|g" "$ROOT_DIR/deploy/mpd.conf" > "$MPD_CONF"
fi

render_unit() {
    sed -e "s|/home/pi/radio|$ROOT_DIR|g" \
        -e "s|$ROOT_DIR/deploy/mpd.conf|$MPD_CONF|g" "$1"
}

for unit in "$ROOT_DIR"/deploy/systemd/*.service; do
    name=$(basename "$unit")

    # Wi-Fi supervisor manipulates iptables and must run as root.
    if [ "$name" = "radio-inetmonitor.service" ]; then
        if [ "$WITH_INETMONITOR" -eq 1 ]; then
            echo "    (system) $name"
            render_unit "$unit" | $SUDO tee "/etc/systemd/system/$name" >/dev/null
        else
            echo "    (skipped) $name - use --with-inetmonitor to install"
        fi
        continue
    fi

    echo "    (user) $name"
    render_unit "$unit" > "$UNIT_DIR/$name"
done

systemctl --user daemon-reload

# Best-effort: make sure the per-user PulseAudio daemon is up first.
systemctl --user enable --now pulseaudio.socket pulseaudio.service 2>/dev/null \
    || echo "warning: could not enable pulseaudio user units; check audio setup." >&2

echo "==> Enabling radio services"
systemctl --user enable --now \
    radio-audio-init.service \
    radio-mpd.service \
    radio-init.service \
    radio-web.service \
    radio-gpio.service

if [ "$WITH_INETMONITOR" -eq 1 ]; then
    echo "==> Enabling root Wi-Fi supervisor"
    $SUDO systemctl daemon-reload
    $SUDO systemctl enable --now radio-inetmonitor.service
fi

# Keep user services alive after logout / before first login.
if command -v loginctl >/dev/null 2>&1; then
    $SUDO loginctl enable-linger "$(id -un)" 2>/dev/null \
        || echo "warning: could not enable linger; user services may start only after login." >&2
fi

# --- done -----------------------------------------------------------------
cat <<EOF

Готово. Установка в: $ROOT_DIR

Дальше:
  1. Откройте config.yaml и задайте как минимум weather.latitude/longitude,
     youtubot.host/user и audio.sink при необходимости.
  2. Проверьте статус:   systemctl --user status radio-web radio-mpd
  3. Логи:               journalctl --user -u radio-web -f
                         journalctl --user -u radio-init --since today
  4. Веб-интерфейс:      http://<ip-радио>:8083
  5. Перезагрузка:       sudo reboot
  6. Wi-Fi-супервизор:   sudo ./deploy/install.sh --with-inetmonitor
                         (нужен root: управляет AP/client и iptables)

После правок units или config.yaml:
  systemctl --user daemon-reload
  systemctl --user restart radio-web radio-gpio
EOF
