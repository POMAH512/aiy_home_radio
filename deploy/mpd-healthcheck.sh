#!/bin/sh
# Самолечение MPD: вызывается systemd (ExecStopPost) после остановки сервиса.
# Если MPD убит сигналом SIGILL (status=4), проверяем целостность системных
# аудио-библиотек и переустанавливаем побитые пакеты: 11.11.2026 SIGILL был
# вызван битым libFLAC.so.8.3.0 (одна инструкция), а не «плохими» файлами.
# Ремонт — не чаще раза в час, чтобы не молотить apt при серии падений.
set -u

LOG=/home/pi/radio/data/logs/mpd-health.log
STAMP=/home/pi/radio/data/.mpd-health.last
PKGS="libflac8 libopus0 libogg0 libvorbis0a libavformat58 libavcodec58 libavutil56 libpulse0"

[ "${EXIT_STATUS:-}" = "4" ] || exit 0

now=$(date +%s)
last=0
[ -f "$STAMP" ] && last=$(cat "$STAMP" 2>/dev/null || echo 0)
if [ $((now - last)) -lt 3600 ]; then
    echo "$(date '+%F %T') SIGILL: ремонт уже пробовали меньше часа назад" >> "$LOG"
    exit 0
fi
echo "$now" > "$STAMP"

bad=""
for p in $PKGS; do
    st=$(dpkg-query -W -f='${Status}' "$p" 2>/dev/null || true)
    case "$st" in
        *"install ok installed"*) ;;
        *) continue ;;
    esac
    if ! dpkg -V "$p" >/dev/null 2>&1; then
        bad="$bad $p"
    fi
done

if [ -z "$bad" ]; then
    echo "$(date '+%F %T') SIGILL: библиотеки целы (виновник — не система)" >> "$LOG"
    exit 0
fi

echo "$(date '+%F %T') SIGILL: побиты пакеты:$bad — переустанавливаю" >> "$LOG"
# shellcheck disable=SC2086
if sudo -n /usr/bin/apt-get install -y --reinstall $bad >> "$LOG" 2>&1; then
    echo "$(date '+%F %T') переустановлено:$bad (MPD подхватит при рестарте)" >> "$LOG"
else
    echo "$(date '+%F %T') ОШИБКА переустановки:$bad" >> "$LOG"
fi
