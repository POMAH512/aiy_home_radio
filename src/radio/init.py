"""Оркестратор инициализации при загрузке (``python -m radio.init``).

Единая упорядоченная и проверяемая последовательность вместо прежнего набора
скриптов (`boot_setup.sh` + `ensure_sink.sh` + `radio -m radio.boot`): каждая фаза
best-effort, логируется в файл ``data/logs/init.log`` и попадает в машинно-читаемый
отчёт ``data/logs/init_report.json``.

Фазы:

- **P0 preflight** — env для ``pactl`` (XDG/DBUS), логирование, ``boot_id``,
  uptime, ``vcgencmd get_throttled`` (с таймаутом), ``/proc/asound/cards``.
- **P1 card** (stage audio) — ждём ALSA-карту voiceHAT ПО ИМЕНИ (не ``card0``);
  при отсутствии — ``sudo modprobe`` трёх модулей в порядке и повторное ожидание.
- **P2 PA + sink** (stage audio) — ``pactl`` готов, настроенный voiceHAT-sink
  присутствует; при только ``auto_null`` перезапуск PulseAudio; дефолт сверяем
  по ``Default Sink:`` из ``pactl info`` (на PA 12.2 ``get-default-sink`` нет).
- **P3 amp** (stage audio) — включение усилителя GPIO16.
- **P4 MPD** (stage all) — ждём MPD, пауза если играет; ``boot.silent`` → флаг
  ``user_paused`` (тот же механизм, что и autoplay).
- **P5 volume** (stage all) — sink = ``audio.sink_volume``, unmute; sink-input MPD
  на 100%; программная громкость MPD = ``audio.boot_volume`` только если задана.
- **P6 chain verify** (stage all, ``boot.verify``) — проверка цепочки и, при
  ``boot.probe``, короткий тестовый сигнал через тот же путь (``TTS.play_file``)
  с проверкой sink-input RUNNING и роста ``hw_ptr``; повтор только на ЯВНОМ провале.
- **P7 greeting** (stage all) — ``probe → jingle1 → речь → jingle2``; шаги
  идемпотентны в пределах одного ``boot_id`` (нельзя озвучить дважды).
  Приветствие best-effort: если до общего дедлайна init осталось меньше
  :data:`_GREETING_MIN_BUDGET`, фаза пропускается с WARNING.

Все операции инъектируемы (``run``, ``tts``, ``mpd``, ``clock``/``sleep`` …), поэтому
фазы тестируются без реальных subprocess/PulseAudio/GPIO.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import amp
from .audio.ducking import AnnouncingFlag
from .audio.pacat import resolve_player
from .audio.session import AudioSession, NullPauser
from .autoplay import set_user_paused
from .config import Config, load_config
from .geo import city_for_greeting
from .logsetup import setup_logging
from .tts import TTS, TTSError

log = logging.getLogger(__name__)

# --- сеть (перенесено из boot.py) ----------------------------------------

#: Сетевые интерфейсы в порядке предпочтения.
_PREFERRED_INTERFACES = ("wlan0", "eth0", "usb0")

#: Подсеть режима точки доступа (см. tools/network/wifi_switcher.py:
#: ``ap_settings.ip`` = 192.168.4.1/24). Этот адрес доступен только клиентам
#: самой точки доступа — SSH и веб из домашней сети по нему не отвечают,
#: поэтому в приветствии его называть нельзя.
_AP_ADDRESS_PREFIX = "192.168.4."

#: Сколько секунд ждать получения IPv4-адреса (сеть поднимается не сразу).
_NETWORK_WAIT_SECONDS = 45.0

#: Пауза между проверками сети.
_NETWORK_POLL_SECONDS = 2.0

_IPV4_RE = re.compile(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})")
_IPV4_FULL_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_ROUTE_SRC_RE = re.compile(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})")

# --- контракт voiceHAT / фазы --------------------------------------------

#: Реальный voiceHAT-sink (ALSA «RPi-simple»). Используется, если ``audio.sink``
#: задан как ``@DEFAULT_SINK@`` (это синтаксис pactl, а не имя устройства).
VOICEHAT_SINK = "alsa_output.platform-soc_sound.stereo-fallback"

#: Таймаут одной команды, сек.
_CMD_TIMEOUT = 5.0

#: Общий жёсткий дедлайн init, сек. У юнита ``TimeoutStartSec=180``: 120 с
#: оставляют запас на штатное завершение, запись отчёта и запас systemd.
_TOTAL_DEADLINE = 120.0
_CARD_WAIT = 30.0
_CARD_MODPROBE_WAIT = 15.0
_PA_WAIT = 20.0
_MPD_WAIT = 15.0

#: Минимальный остаток бюджета, при котором P7 вообще начинает приветствие, сек.
#: Джингл + речь + финальный джингл длятся ~10-12 с; при меньшем остатке
#: приветствие не успевает и только задерживает загрузку — лучше пропустить.
_GREETING_MIN_BUDGET = 15.0

#: Сколько секунд бюджета P7 резервируем под синтез и проигрывание фразы, сек.
#: Ожидание сети не должно съедать время, необходимое на саму речь.
_GREETING_SPEECH_RESERVE = 10.0

#: Шаги приветствия (идемпотентность в пределах ``boot_id``).
_GREETING_STEPS = ("jingle1", "speech", "jingle2")

#: Фазы modprobe (порядок важен: CPU-DAI → кодек → машина).
_CARD_MODULES = (
    "snd-soc-bcm2835-i2s",
    "snd-soc-googlevoicehat-codec",
    "snd-soc-rpi-simple-soundcard",
)
#: Проверка цепочки: попытки/пауза/шаг выборки hw_ptr.
_VERIFY_RETRIES = 3
_VERIFY_BACKOFF = 2.0
_HW_SAMPLE_GAP = 0.3

#: Имя файла отчёта/лога.
REPORT_NAME = "init_report.json"
LOG_NAME = "init"


# --- утилиты представления -----------------------------------------------

class _Failed:
    """Заглушка результата команды при сбое запуска (rc≠0)."""

    def __init__(self, message: str = ""):
        self.returncode = 1
        self.stdout = ""
        self.stderr = message


def _default_run(args: List[str], timeout: float = _CMD_TIMEOUT) -> Any:
    """Системный запуск команды; локаль C — англ. ключи ``pactl``."""
    env = dict(os.environ)
    # Force the C locale: the Pi inherits LC_ALL=ru_RU.UTF-8, which makes
    # ``pactl`` print localized keys ("Аудиоприёмник №0", "Имя:", "Состояние:")
    # and breaks every English-key parser below. ``setdefault`` was not enough
    # because the variable is already present in the environment.
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    try:
        return subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, env=env
        )
    except Exception as exc:  # noqa: BLE001 - таймаут/нет команды
        log.debug("init: команда не удалась (%s): %s", args[:1], exc)
        return _Failed(str(exc))


def _stdout(result: Any) -> str:
    return getattr(result, "stdout", "") or ""


def _rc(result: Any) -> int:
    try:
        return int(getattr(result, "returncode", 1))
    except (TypeError, ValueError):
        return 1


# --- парсеры (чистые, тестируемые) ---------------------------------------

_CARD_RE = re.compile(r"\s*(\d+)\s*\[([^\]]+)\]")
_HW_PTR_RE = re.compile(r"hw_ptr\s*:\s*(\d+)")
_STATE_RE = re.compile(r"state\s*:\s*(\w+)")
_PERCENT_RE = re.compile(r"(\d+)%")
_DEFAULT_SINK_RE = re.compile(r"^\s*Default Sink:\s*(\S+)", re.MULTILINE)
_SINK_HEADER_RE = re.compile(r"^\s*Sink #\d+")
_SINK_NAME_RE = re.compile(r"^\s*Name:\s*(\S+)")
_SINK_MUTE_RE = re.compile(r"^\s*Mute:\s*(yes|no)\b", re.IGNORECASE)


def parse_cards(text: str) -> List[Tuple[int, str]]:
    """Список ``(индекс, короткое имя)`` из ``/proc/asound/cards``."""
    out: List[Tuple[int, str]] = []
    for line in (text or "").splitlines():
        match = _CARD_RE.match(line)
        if match:
            out.append((int(match.group(1)), match.group(2).strip()))
    return out


def parse_short_sinks(text: str) -> List[str]:
    """Имена sink'ов из ``pactl list short sinks`` (второе поле)."""
    names: List[str] = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            names.append(parts[1].strip())
            continue
        tokens = line.split()
        if len(tokens) >= 2:
            names.append(tokens[1])
    return names


def parse_default_sink(text: str) -> Optional[str]:
    """Имя default sink из ``pactl get-default-sink`` (первая непустая строка).

    На PulseAudio 12.2 (Debian Buster) такой команды нет, поэтому основной
    источник — :func:`parse_default_sink_info`; эта функция оставлена как
    совместимый fallback для новых версий.
    """
    for line in (text or "").splitlines():
        name = line.strip()
        if name:
            return name
    return None


def parse_default_sink_info(text: str) -> Optional[str]:
    """``Default Sink:`` из вывода ``pactl info`` (работает на PA 12.2)."""
    match = _DEFAULT_SINK_RE.search(text or "")
    return match.group(1).strip() if match else None


def _sink_blocks(text: str) -> List[List[str]]:
    """Разбивает ``pactl list sinks`` на блоки (каждый начинается с ``Sink #``)."""
    blocks: List[List[str]] = []
    current: Optional[List[str]] = None
    for line in (text or "").splitlines():
        if _SINK_HEADER_RE.match(line):
            current = [line]
            blocks.append(current)
        elif current is not None:
            current.append(line)
    return blocks


def _sink_block(text: str, sink_name: str) -> Optional[List[str]]:
    """Блок нужного sink'а из ``pactl list sinks`` (по полю ``Name:``)."""
    for block in _sink_blocks(text):
        for line in block:
            match = _SINK_NAME_RE.match(line)
            if match:
                if match.group(1).strip() == sink_name:
                    return block
                break
    return None


def parse_sink_mute(text: str, sink_name: str) -> Optional[bool]:
    """``Mute:`` нужного sink'а из ``pactl list sinks`` (``None`` — не нашли).

    На PA 12.2 ``pactl get-sink-mute`` не существует, поэтому читаем блок.
    Провал команды (``No valid command specified.``) не содержит ни ``Sink #``,
    ни ``Name:`` → ``None``, а не ложный ``False``.
    """
    block = _sink_block(text, sink_name)
    if block is None:
        return None
    for line in block:
        match = _SINK_MUTE_RE.match(line)
        if match:
            return match.group(1).strip().lower() == "yes"
    return None


def parse_sink_volume_percent(text: str, sink_name: str) -> Optional[int]:
    """Громкость нужного sink'а (первое ``NNN%`` в его ``Volume:``) или ``None``."""
    block = _sink_block(text, sink_name)
    if block is None:
        return None
    for line in block:
        if line.lstrip().lower().startswith("volume:"):
            match = _PERCENT_RE.search(line)
            if match:
                return int(match.group(1))
    return None


def parse_hw_ptr(text: str) -> Optional[int]:
    """``hw_ptr`` из ``/proc/asound/.../sub0/status`` (или ``None``)."""
    match = _HW_PTR_RE.search(text or "")
    return int(match.group(1)) if match else None


def parse_pcm_state(text: str) -> Optional[str]:
    """``state`` (RUNNING/SETUP/…) из статуса PCM."""
    match = _STATE_RE.search(text or "")
    return match.group(1).upper() if match else None


def parse_percent(text: str) -> Optional[int]:
    """Первое ``N%`` из вывода (или ``None``)."""
    match = _PERCENT_RE.search(text or "")
    return int(match.group(1)) if match else None


def parse_mute(text: str) -> Optional[bool]:
    """``True`` — mute on, ``False`` — off, ``None`` — не распознано."""
    low = (text or "").lower()
    if "yes" in low:
        return True
    if "no" in low:
        return False
    return None


def _sink_input_blocks(text: str) -> List[List[str]]:
    """Разбивает ``pactl list sink-inputs`` на блоки (по ``Sink Input #``)."""
    blocks: List[List[str]] = []
    current: Optional[List[str]] = None
    for line in (text or "").splitlines():
        if line.lstrip().startswith("Sink Input #"):
            current = [line]
            blocks.append(current)
        elif current is not None:
            current.append(line)
    return blocks


def sink_input_running(text: str, app_name: str) -> bool:
    """Есть ли sink-input приложения в состоянии ``RUNNING``."""
    name = (app_name or "").lower()
    if not name:
        return False
    for block in _sink_input_blocks(text):
        blob = "\n".join(block).lower()
        if "application.name" in blob and name in blob and "state: running" in blob:
            return True
    return False


def classify_probe(
    hw_ptrs: List[Optional[int]], sink_running: Optional[bool] = None
) -> str:
    """Итог проверки проигрывания: ``ok`` / ``fail`` / ``ambiguous``.

    - два ``hw_ptr``, второй больше → ``ok`` (звук реально идёт);
    - равны (замер) → ``fail``;
    - иных данных нет и sink-input так и не появился → ``fail`` (явный провал);
    - прочее (не хватает данных) → ``ambiguous`` (считаем сделанным, не повторяем).
    """
    values = list(hw_ptrs or [])[:2]
    while len(values) < 2:
        values.append(None)
    a, b = values[0], values[1]
    if a is not None and b is not None:
        if b > a:
            return "ok"
        if b == a:
            return "fail"
    if sink_running is False:
        return "fail"  # плеер не создал sink-input — определённый провал
    return "ambiguous"


# --- сетевые/аудио хелперы (перенесено из boot.py) -----------------------

def interface_ipv4(interface: str) -> Optional[str]:
    """IPv4-адрес интерфейса через ``ip -4 addr show <if>`` (только stdlib)."""
    try:
        result = subprocess.run(
            ["ip", "-4", "addr", "show", interface],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Не удалось выполнить ip для %s: %s", interface, exc)
        return None
    match = _IPV4_RE.search(result.stdout or "")
    return match.group(1) if match else None


def _hostname_ipv4() -> Optional[str]:
    """Первый IPv4 из ``hostname -I`` (резервный способ)."""
    try:
        result = subprocess.run(
            ["hostname", "-I"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Не удалось выполнить hostname -I: %s", exc)
        return None
    for token in (result.stdout or "").split():
        if _IPV4_FULL_RE.fullmatch(token):
            return token
    return None


def _route_source_ipv4() -> Optional[str]:
    """IPv4-источник маршрута по умолчанию через ``ip -4 route get``.

    Это адрес того интерфейса, через который машина реально выходит наружу
    (кабель ``eth0`` при поднятой точке доступа или ``wlan0`` в клиентском
    режиме) — именно по нему работают SSH и веб-интерфейс.
    """
    try:
        result = subprocess.run(
            ["ip", "-4", "route", "get", "1.1.1.1"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Не удалось выполнить ip route get: %s", exc)
        return None
    match = _ROUTE_SRC_RE.search(result.stdout or "")
    return match.group(1) if match else None


def resolve_ip() -> str:
    """IPv4, по которому доступны SSH и веб-интерфейс.

    Порядок: источник маршрута по умолчанию → ``wlan0``/``eth0``/``usb0`` →
    ``hostname -I``. Адрес точки доступа (192.168.4.0/24) пропускается: он живёт
    только для клиентов AP, из домашней сети по нему не подключиться.
    Если других адресов нет — называем хотя бы его.
    """
    candidates: List[str] = []
    route_address = _route_source_ipv4()
    if route_address:
        candidates.append(route_address)
    for interface in _PREFERRED_INTERFACES:
        address = interface_ipv4(interface)
        if address:
            candidates.append(address)
    host_address = _hostname_ipv4()
    if host_address:
        candidates.append(host_address)

    for address in candidates:
        if not address.startswith(_AP_ADDRESS_PREFIX):
            return address
    return candidates[0] if candidates else "неизвестен"


def spell_ip(address: str) -> str:
    """Заменяет точки в IP пробелами: TTS читает цифры с естественными паузами."""
    return address.replace(".", " ")


def greeting_text(
    address: str, hour: Optional[int] = None, city: Optional[str] = None
) -> str:
    """Фраза приветствия по времени суток, с адресом, удобным для произнесения.

    ``hour`` (0..23) — для тестов; по умолчанию берётся текущий локальный час.
    ``city`` — город из ``geo.json``; если его нет, называем только IP.
    """
    if hour is None:
        hour = datetime.now().hour
    if 5 <= hour < 12:
        welcome = "Доброе утро!"
    elif 12 <= hour < 17:
        welcome = "Добрый день!"
    elif 17 <= hour < 23:
        welcome = "Добрый вечер!"
    else:
        welcome = "Доброй ночи!"
    place = spell_ip(address)
    if city and city.strip():
        place = f"{city.strip()}, {place}"
    return f"{welcome} Я домашнее радио. Мой адрес: {place}"


def ensure_amp(config: Config) -> bool:
    """Best-effort включает усилитель voiceHAT; логирует результат, не падает."""
    try:
        ok = amp.ensure_amp(pin=config.gpio.amp_pin)
    except Exception as exc:  # noqa: BLE001 - усилитель не критичен для загрузки
        log.debug("Не удалось проверить усилитель voiceHAT: %s", exc)
        return False
    log.info("Усилитель voiceHAT: %s", "включён" if ok else "не подтверждён")
    return ok


def wait_for_network(timeout: float = _NETWORK_WAIT_SECONDS) -> bool:
    """Ограниченно ждёт появления IPv4-адреса (сеть поднимается не сразу)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if resolve_ip() != "неизвестен":
            return True
        time.sleep(_NETWORK_POLL_SECONDS)
    return resolve_ip() != "неизвестен"


def target_sink(cfg: Config) -> str:
    """Реальный sink для громкости/проверок.

    ``audio.sink`` по умолчанию ``@DEFAULT_SINK@`` — это синтаксис pactl, а не имя
    PA-устройства; тогда берём voiceHAT-sink. Заданное имя используем как есть.
    """
    sink = str(getattr(cfg.audio, "sink", "") or "")
    if sink and not sink.startswith("@"):
        return sink
    return VOICEHAT_SINK


def read_boot_id() -> str:
    """``boot_id`` ядра (``/proc/sys/kernel/random/boot_id``) или таймстамп."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return f"unknown-{int(time.time())}"


# --- оркестратор ----------------------------------------------------------

class InitRunner:
    """Выполняет фазы P0..P7; ни одна фаза не роняет процесс."""

    def __init__(
        self,
        cfg: Config,
        *,
        stage: str = "all",
        run: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        mpd: Any = None,
        tts: Any = None,
        player_resolver: Callable[[str], Optional[str]] = resolve_player,
        amp_reader: Callable[..., Optional[int]] = amp.read_amp_level,
        card_indexer: Callable[[], Optional[int]] = amp.card_index_by_name,
        ensure_amp_fn: Optional[Callable[[Config], bool]] = None,
        boot_id: Optional[str] = None,
        report_path: Optional[Path] = None,
        probe_path: Optional[Path] = None,
        network_wait: Optional[Callable[..., bool]] = None,
        ip_resolver: Optional[Callable[[], str]] = None,
    ) -> None:
        self.cfg = cfg
        self.stage = stage if stage in ("audio", "all") else "all"
        self._run_cmd = run or _default_run
        self._clock = clock
        self._sleep = sleep
        self._mpd = mpd
        self._tts = tts
        self._player_resolver = player_resolver
        self._amp_reader = amp_reader
        self._card_indexer = card_indexer
        self._ensure_amp_fn = ensure_amp_fn or ensure_amp
        self._network_wait = network_wait or wait_for_network
        self._ip_resolver = ip_resolver or resolve_ip
        self.boot_id = boot_id if boot_id is not None else read_boot_id()
        self.report_path = Path(
            report_path or (Path(cfg.paths.log_dir) / REPORT_NAME)
        )
        self.probe_path = Path(
            probe_path or (Path(cfg.paths.sounds_dir) / "_probe.wav")
        )
        self._started_at = self._clock()
        self._total_deadline = self._started_at + _TOTAL_DEADLINE
        self._prior = self._read_report()
        self.report: Dict[str, Any] = {
            "boot_id": self.boot_id,
            "stage": self.stage,
            "started": datetime.now().isoformat(timespec="seconds"),
            "phases": {},
        }

    # --- инфраструктура --------------------------------------------------

    def _run(self, args: List[str], timeout: float = _CMD_TIMEOUT) -> Any:
        try:
            return self._run_cmd(args, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - раннер не должен ронять фазу
            return _Failed(str(exc))

    def _text(self, args: List[str], timeout: float = _CMD_TIMEOUT) -> str:
        return _stdout(self._run(args, timeout))

    def _phase_deadline(self, seconds: float) -> float:
        return min(self._total_deadline, self._clock() + float(seconds))

    def _remaining(self, deadline: Optional[float] = None) -> float:
        """Сколько секунд осталось до дедлайна (не меньше нуля)."""
        limit = self._total_deadline if deadline is None else float(deadline)
        return max(0.0, limit - self._clock())

    def _at_total(self) -> bool:
        return self._clock() >= self._total_deadline

    def _lazy_mpd(self) -> Any:
        if self._mpd is None:
            from .mpdctl import MPDController

            self._mpd = MPDController(self.cfg.mpd)
        return self._mpd

    def _lazy_tts(self) -> Any:
        if self._tts is None:
            self._tts = TTS(
                self.cfg.audio, self.cfg.paths.voice_cache_dir, self.cfg.net
            )
        return self._tts

    def _read_report(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_report(self) -> None:
        self.report["finished"] = datetime.now().isoformat(timespec="seconds")
        try:
            self.report_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.report_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.report_path)
        except OSError:
            log.debug("init: не удалось записать отчёт", exc_info=True)

    # --- P0 preflight ----------------------------------------------------

    def p0_preflight(self) -> str:
        os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
        os.environ.setdefault(
            "DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus"
        )
        self.report["uptime"] = self._uptime()
        self.report["throttled"] = self._throttled()
        self.report["cards"] = self._cards_text()
        log.info(
            "init: stage=%s boot_id=%s uptime=%s throttled=%s",
            self.stage,
            self.boot_id,
            self.report.get("uptime"),
            self.report.get("throttled"),
        )
        return "ok"

    def _uptime(self) -> Optional[float]:
        try:
            first = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
            return float(first)
        except (OSError, ValueError, IndexError):
            return None

    def _throttled(self) -> Optional[str]:
        # ``vcgencmd`` может подвиснуть — жёсткий таймаут.
        text = self._text(["vcgencmd", "get_throttled"], timeout=3.0).strip()
        return text or None

    def _cards_text(self) -> str:
        try:
            return Path("/proc/asound/cards").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return ""

    # --- P1 card ---------------------------------------------------------

    def p1_card(self) -> str:
        if self._have_card():
            return "ok"
        deadline = self._phase_deadline(_CARD_WAIT)
        while self._clock() < deadline and not self._at_total():
            self._sleep(1.0)
            if self._have_card():
                return "ok"
        for module in _CARD_MODULES:
            result = self._run(["sudo", "modprobe", module])
            # Код возврата обязателен: без passwordless-правила sudo rc≠0, и
            # без проверки причина «карта не собралась» терялась бы в логе.
            rc = _rc(result)
            if rc != 0:
                detail = (getattr(result, "stderr", "") or "").strip()
                log.error(
                    "init: sudo modprobe %s завершился с кодом %s%s",
                    module,
                    rc,
                    f": {detail}" if detail else "",
                )
        deadline = self._phase_deadline(_CARD_MODPROBE_WAIT)
        while self._clock() < deadline and not self._at_total():
            if self._have_card():
                return "ok"
            self._sleep(1.0)
        log.error("init: voiceHAT-карта не собралась (modprobe не помог)")
        return "fail"

    def _have_card(self) -> bool:
        try:
            return self._card_indexer() is not None
        except Exception:  # noqa: BLE001
            return False

    # --- P2 PA + sink ----------------------------------------------------

    def p2_pa_sink(self) -> str:
        sink = target_sink(self.cfg)
        deadline = self._phase_deadline(_PA_WAIT)
        ready = False
        info_text = ""
        while self._clock() < deadline and not self._at_total():
            result = self._run(["pactl", "info"])
            if _rc(result) == 0:
                info_text = _stdout(result)
                ready = True
                break
            self._sleep(1.0)
        if not ready:
            log.error("init: PulseAudio не отвечает (pactl info)")
            return "fail"

        attempts = 0
        sinks = parse_short_sinks(self._text(["pactl", "list", "short", "sinks"]))
        while sink not in sinks and attempts < 2 and not self._at_total():
            attempts += 1
            log.warning("init: sink %s отсутствует — рестарт PulseAudio", sink)
            self._run(["systemctl", "--user", "restart", "pulseaudio"])
            self._sleep(3.0)
            sinks = parse_short_sinks(self._text(["pactl", "list", "short", "sinks"]))

        if sink not in sinks:
            log.error("init: voiceHAT-sink %s не появился", sink)
            return "fail"

        # PA 12.2 (Buster): команды ``get-default-sink`` нет — берём из ``pactl info``.
        default = parse_default_sink_info(info_text)
        if default != sink:
            self._run(["pactl", "set-default-sink", sink])
        return "ok"

    # --- P3 amp ----------------------------------------------------------

    def p3_amp(self) -> str:
        pin = self.cfg.gpio.amp_pin
        before = self._safe_amp_read(pin)
        ok = False
        try:
            ok = bool(self._ensure_amp_fn(self.cfg))
        except Exception as exc:  # noqa: BLE001
            log.debug("init: ensure_amp упал: %s", exc)
        after = self._safe_amp_read(pin)
        self.report["amp"] = {
            "pin": pin,
            "before": before,
            "after": after,
            "ok": ok,
        }
        return "ok" if ok else "fail"

    def _safe_amp_read(self, pin: int) -> Optional[int]:
        try:
            return self._amp_reader(pin)
        except Exception:  # noqa: BLE001
            return None

    # --- P4 MPD ----------------------------------------------------------

    def p4_mpd(self) -> str:
        md = self._lazy_mpd()
        deadline = self._phase_deadline(_MPD_WAIT)
        up = False
        while self._clock() < deadline and not self._at_total():
            try:
                md.status()
                up = True
                break
            except Exception:  # noqa: BLE001 - MPD ещё поднимается
                self._sleep(1.0)
        if up:
            try:
                if (md.status() or {}).get("state") == "play":
                    md.pause()
                    self.report["mpd_paused"] = True
            except Exception as exc:  # noqa: BLE001
                log.debug("init: не удалось поставить MPD на паузу: %s", exc)
        else:
            log.warning("init: MPD не ответил за %.0f с", _MPD_WAIT)

        if getattr(self.cfg.boot, "silent", True):
            try:
                set_user_paused(self.cfg.paths.data_dir, True)
                self.report["user_paused"] = True
                log.info("init: boot.silent — выставлен user_paused (ждём «play»)")
            except Exception as exc:  # noqa: BLE001
                log.debug("init: не удалось выставить user_paused: %s", exc)
        return "ok" if up else "fail"

    # --- P5 volume -------------------------------------------------------

    def p5_volume(self) -> str:
        cfg = self.cfg
        sink = target_sink(cfg)
        level = max(0, min(100, int(getattr(cfg.audio, "sink_volume", 100))))
        # ЕДИНСТВЕННОЕ место записи громкости sink (константа железа).
        # Пользовательская ручка — громкость MPD; sink в рантайме не меняем.
        self._run(["pactl", "set-sink-volume", sink, f"{level}%"])
        self._run(["pactl", "set-sink-mute", sink, "0"])

        input_idx = self._find_sink_input(
            str(getattr(cfg.audio, "duck_input_name", "") or "")
        )
        stream_volume: Optional[int] = None
        if input_idx is not None:
            # Громкость потока MPD — владение ducking'а; здесь только стартовое
            # значение 100%, пока музыка ещё не играла.
            self._run(
                ["pactl", "set-sink-input-volume", str(input_idx), "100%"]
            )
            stream_volume = 100

        boot_volume = getattr(cfg.audio, "boot_volume", None)
        if boot_volume is None:
            # Явной «громкости MPD при старте» нет — берём boot.volume
            # (громкость при включении питания): иначе после загрузки
            # остаётся громкость из state-файла MPD (случайно громкая).
            boot_volume = getattr(cfg.boot, "volume", None)
        md = self._lazy_mpd()
        if boot_volume is not None:
            try:
                md.set_volume(int(boot_volume))
            except Exception as exc:  # noqa: BLE001
                log.debug("init: не удалось задать громкость MPD: %s", exc)
        try:
            mpd_volume: Optional[int] = int(md.volume())
            if mpd_volume is not None and mpd_volume < 0:
                mpd_volume = None
        except Exception:  # noqa: BLE001 - MPD может быть недоступен
            mpd_volume = None
        log.info(
            "init: громкость mpd=%s%% sink=%s%% stream=%s%% "
            "(ручка = MPD; sink — константа; поток — только ducking)",
            "?" if mpd_volume is None else mpd_volume,
            level,
            "?" if stream_volume is None else stream_volume,
        )
        self.report["volume"] = {
            "sink": level,
            "mpd_boot": boot_volume,
            "stream": stream_volume,
            "mpd": mpd_volume,
        }
        return "ok"

    def _find_sink_input(self, app_name: str) -> Optional[int]:
        if not app_name:
            return None
        from .tts import parse_sink_input_index

        text = self._text(["pactl", "list", "sink-inputs"])
        return parse_sink_input_index(text, app_name)

    # --- P6 chain verify -------------------------------------------------

    def chain_ready(self) -> Dict[str, Any]:
        """Проверка готовности цепочки (без запуска звука).

        Использует только команды, существующие на PulseAudio 12.2 (Debian
        Buster): ``pactl info`` (там есть ``Default Sink:``), ``pactl list short
        sinks`` и ``pactl list sinks`` (блоки с ``Name:``/``Mute:``/``Volume:``).
        ``get-default-sink``/``get-sink-mute``/``get-sink-volume`` на 12.2
        отвечают ``No valid command specified.`` и давали ложные минусы.
        """
        sink = target_sink(self.cfg)
        checks: Dict[str, bool] = {}
        checks["card"] = self._have_card()
        info_result = self._run(["pactl", "info"])
        checks["pactl"] = _rc(info_result) == 0
        default = parse_default_sink_info(_stdout(info_result))
        sinks = parse_short_sinks(self._text(["pactl", "list", "short", "sinks"]))
        checks["sink"] = sink in sinks
        checks["default_sink"] = default == sink
        sinks_text = self._text(["pactl", "list", "sinks"])
        checks["unmuted"] = parse_sink_mute(sinks_text, sink) is False
        volume = parse_sink_volume_percent(sinks_text, sink)
        checks["volume"] = bool(volume and volume > 0)
        try:
            checks["player"] = self._player_resolver(self.cfg.audio.player) is not None
        except Exception:  # noqa: BLE001
            checks["player"] = False
        checks["amp"] = self._safe_amp_read(self.cfg.gpio.amp_pin) == 1
        return {"ok": all(checks.values()), "checks": checks}

    def _ensure_probe(self) -> Optional[Path]:
        path = self.probe_path
        if path.is_file():
            return path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        result = self._run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.4",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-y",
                str(path),
            ],
            timeout=15.0,
        )
        return path if (_rc(result) == 0 and path.is_file()) else None

    def _read_hw_ptr(self, card_idx: Optional[int]) -> Optional[int]:
        if card_idx is None:
            return None
        try:
            text = Path(
                f"/proc/asound/card{card_idx}/pcm0p/sub0/status"
            ).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return parse_hw_ptr(text)

    def verify_played(
        self,
        probe: Optional[Path] = None,
        *,
        play: Optional[Callable[[], None]] = None,
        hw_ptr: Optional[Callable[[], Optional[int]]] = None,
        sink_inputs: Optional[Callable[[], str]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> Dict[str, Any]:
        """Проигрывает пробу и проверяет, что звук РЕАЛЬНО идёт.

        Проба играется БЕЗ звука (``volume=0``) и без хвостового пада
        (``pad_ms=0, wait_pad=False``): для роста ``hw_ptr`` достаточно
        беззвучного потока, и это убирает 440-Гц бип на каждой загрузке и его
        3-секундный зазор перед первым джинглом приветствия.

        Ждём: (a) sink-input плеера в состоянии RUNNING и (b) рост ``hw_ptr``
        (авторитетно). ``play`` запускается в фоне, пока берём два отсчёта hw_ptr.
        """
        tts = self._lazy_tts()
        target = Path(probe) if probe is not None else self.probe_path
        player = self._player_resolver(self.cfg.audio.player)
        card = self._have_index()
        gap = _HW_SAMPLE_GAP if sleep is None else 0.0

        play = play or (
            lambda: tts.play_file(target, volume=0, pad_ms=0, wait_pad=False)
        )
        read_hw = hw_ptr or (lambda: self._read_hw_ptr(card))
        read_inputs = sink_inputs or (
            lambda: self._text(["pactl", "list", "sink-inputs"])
        )
        do_sleep = sleep or self._sleep

        outcome: Dict[str, Any] = {"done": False, "error": None}

        def _play() -> None:
            try:
                play()
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = str(exc)
            finally:
                outcome["done"] = True

        thread = threading.Thread(target=_play, daemon=True)
        thread.start()
        hw_ptrs: List[Optional[int]] = []
        running = False
        try:
            do_sleep(gap)
            running = sink_input_running(read_inputs(), player or "")
            hw_ptrs.append(read_hw())
            do_sleep(gap)
            hw_ptrs.append(read_hw())
        finally:
            thread.join(timeout=15.0)
        result = classify_probe(hw_ptrs, running)
        return {
            "result": result,
            "hw_ptrs": hw_ptrs,
            "sink_running": running,
            "player": player,
            "error": outcome["error"],
        }

    def _have_index(self) -> Optional[int]:
        try:
            return self._card_indexer()
        except Exception:  # noqa: BLE001
            return None

    def p6_verify(self) -> str:
        if not getattr(self.cfg.boot, "verify", True):
            return "skipped"
        ready = self.chain_ready()
        self.report["chain"] = ready
        if not ready["ok"]:
            log.warning("init: цепочка не готова: %s", ready["checks"])
            self.p3_amp()
            self.p2_pa_sink()

        if not getattr(self.cfg.boot, "probe", True):
            return "ok" if ready["ok"] else "fail"

        probe = self._ensure_probe()
        if probe is None:
            log.warning("init: не удалось подготовить пробу")
            return "ambiguous"
        for attempt in range(_VERIFY_RETRIES):
            outcome = self.verify_played(probe)
            self.report["probe"] = outcome
            result = outcome["result"]
            if result == "ok":
                return "ok"
            if result == "ambiguous":
                return "ambiguous"  # однозначности нет — не повторяем
            log.warning(
                "init: проба не подтвердилась (%s), попытка %d/%d",
                outcome,
                attempt + 1,
                _VERIFY_RETRIES,
            )
            self.p3_amp()
            self.p2_pa_sink()
            self._sleep(_VERIFY_BACKOFF)
        return "fail"

    # --- P7 greeting -----------------------------------------------------

    def _greeting_volume(self) -> Optional[int]:
        boot_volume = getattr(self.cfg.boot, "volume", None)
        if boot_volume is not None:
            return max(0, min(100, int(boot_volume)))
        mpd_volume: Optional[int]
        try:
            mpd_volume = int(self._lazy_mpd().volume())
        except Exception:  # noqa: BLE001
            mpd_volume = None
        if mpd_volume is None or mpd_volume < 0:
            return None
        headroom = int(getattr(self.cfg.audio, "announce_headroom", 10) or 0)
        return max(0, min(100, mpd_volume + headroom))

    def _geo_city(self) -> Optional[str]:
        """Город для приветствия: кэш, а при смене публичного IP — свежий.

        Возраст кэша сам по себе не признак устаревания: устройство может
        стоять выключенным ночь в том же городе. Признак переезда — смена
        публичного IP; тогда гео обновляется ДО приветствия (вариант B).
        Нет сети или IP не изменился — говорим кэшированный город мгновенно.
        """
        try:
            return city_for_greeting(self.cfg)
        except Exception as exc:  # noqa: BLE001 - город не критичен для загрузки
            log.debug("init: город не определён: %s", exc)
            return None

    def _greeting_done(self) -> Dict[str, bool]:
        prior = self._prior
        if isinstance(prior, dict) and prior.get("boot_id") == self.boot_id:
            greeting = prior.get("greeting")
            if isinstance(greeting, dict):
                # Только шаги: служебные поля skipped/reason не должны
                # превращаться в «шаг выполнен» при чтении прошлого отчёта.
                return {
                    step: bool(greeting.get(step))
                    for step in _GREETING_STEPS
                    if step in greeting
                }
        return {}

    def p7_greeting(self, deadline: Optional[float] = None) -> str:
        """Приветствие; best-effort и в пределах общего бюджета init.

        ``deadline`` — АБСОЛЮТНЫЙ дедлайн init (monotonic), который передаёт
        :meth:`run`. Если остатка меньше :data:`_GREETING_MIN_BUDGET`, фаза
        штатно пропускается: инициализация важнее приветствия. Ожидание сети
        ограничено остатком бюджета, но синтез/проигрывание не прерываются —
        после них фаза всё равно завершается (бюджет не продлевается).
        """
        if not getattr(self.cfg.boot, "enabled", True):
            return "disabled"
        if deadline is None:
            deadline = self._total_deadline
        remaining = self._remaining(deadline)
        done: Dict[str, Any] = {}
        if remaining < _GREETING_MIN_BUDGET:
            log.warning(
                "init: приветствие пропущено: бюджет инициализации исчерпан "
                "(осталось %.1f с, нужно %.1f с)",
                remaining,
                _GREETING_MIN_BUDGET,
            )
            done.update(self._greeting_done())
            done.update(
                {
                    "skipped": True,
                    "reason": "budget",
                    "remaining": round(remaining, 1),
                }
            )
            self.report["greeting"] = done
            return "skipped"

        done.update(self._greeting_done())
        volume = self._greeting_volume()
        jingle = Path(self.cfg.paths.sounds_dir) / str(self.cfg.boot.jingle)
        tts = self._lazy_tts()

        if not done.get("jingle1"):
            # Холодный старт звука: гасим первое возможное залипание тишиной,
            # иначе приветствие повторится целиком (см. ``Tts.prewarm``).
            prewarm = getattr(tts, "prewarm", None)
            if callable(prewarm):
                try:
                    prewarm()
                except Exception as exc:  # noqa: BLE001 - прогрев не критичен
                    log.debug("init: прогрев звука не удался: %s", exc)
            # Пад остаётся в потоке, но не ждём его целиком: речь начинается,
            # пока тишина пада ещё доигрывается (убирает 3-с паузу между частями).
            self._play_jingle(tts, jingle, volume, wait_pad=False)
            done["jingle1"] = True

        if not done.get("speech"):
            # Ждём сеть только на «свободный» остаток: резерв нужен на синтез
            # и проигрывание фразы. При исчерпанном бюджете не ждём вовсе.
            wait_budget = self._remaining(deadline) - _GREETING_SPEECH_RESERVE
            if wait_budget > 0:
                try:
                    self._network_wait(
                        timeout=min(_NETWORK_WAIT_SECONDS, wait_budget)
                    )
                except Exception as exc:  # noqa: BLE001
                    log.debug("init: сеть не дождались: %s", exc)
            else:
                log.debug("init: сеть не ждём — бюджет приветствия исчерпан")
            address = self._ip_resolver()
            city = self._geo_city()
            try:
                # Во время boot MPD не играет — пауза не нужна. Речь идёт без
                # ducking'а и с pad_ms=0 на фразу: начинается, пока хвостовой
                # пад джингла ещё доигрывается.
                AudioSession(tts, NullPauser(), AnnouncingFlag()).speak_text(
                    tts.synthesize,
                    greeting_text(address, city=city),
                    volume=volume,
                    duck=False,
                    # Приветствие — первый звук после загрузки. На холодном
                    # старте общий PCM-поток залипает после паузы между
                    # фразами (см. Tts.prewarm), и приветствие повторялось бы
                    # целиком; пофразовый пайплайн ffmpeg|pacat этим не страдает.
                    use_stream=False,
                )
            except TTSError as exc:
                log.warning("init: не удалось озвучить приветствие: %s", exc)
            except Exception as exc:  # noqa: BLE001
                log.warning("init: сбой приветствия: %s", exc)
            done["speech"] = True
            done["city"] = city

        if not done.get("jingle2"):
            # Финальный джингл ждёт полный duration + pad: хвост защищён.
            self._play_jingle(tts, jingle, volume)
            done["jingle2"] = True

        # ``skipped`` фиксируется всегда: по отчёту видно, играло ли приветствие.
        done["skipped"] = False
        done["reason"] = None
        self.report["greeting"] = done
        return "ok"

    def _play_jingle(
        self,
        tts: Any,
        jingle: Path,
        volume: Optional[int],
        wait_pad: bool = True,
    ) -> None:
        if not jingle.is_file():
            log.warning("init: джингл не найден: %s", jingle)
            return
        try:
            tts.play_file(jingle, volume=volume, wait_pad=wait_pad)
        except TTSError as exc:
            log.warning("init: джингл не сыграл: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("init: сбой джингла: %s", exc)

    # --- запуск ----------------------------------------------------------

    def _safe(self, name: str, fn: Callable[[], str]) -> str:
        try:
            status = fn()
        except Exception as exc:  # noqa: BLE001 - фаза не роняет процесс
            log.exception("init: фаза %s упала: %s", name, exc)
            status = "error"
        self.report["phases"][name] = status
        log.info("init: фаза %s → %s", name, status)
        return status

    def run(self) -> Dict[str, Any]:
        """Выполняет все фазы для выбранного stage; возвращает отчёт."""
        # Общий бюджет зафиксирован при создании раннера и НЕ продлевается
        # аудио-шагами. P7 получает абсолютный дедлайн (а не своё окно),
        # поэтому остаток считается от конца всей инициализации.
        deadline = self._total_deadline
        self._safe("p0", self.p0_preflight)
        self._safe("p1", self.p1_card)
        self._safe("p2", self.p2_pa_sink)
        self._safe("p3", self.p3_amp)
        if self.stage == "all":
            self._safe("p4", self.p4_mpd)
            self._safe("p5", self.p5_volume)
            self._safe("p6", self.p6_verify)
            # Приветствие best-effort: при исчерпанном бюджете фаза сама
            # вернёт "skipped", а run продолжится (фазы после неё не блокируются).
            self._safe("p7", lambda: self.p7_greeting(deadline=deadline))
        self._write_report()
        return self.report


def _parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="radio.init", description="Инициализация радио при загрузке"
    )
    parser.add_argument(
        "--stage",
        choices=("audio", "all"),
        default="all",
        help="audio — только звук (карта/sink/усилитель); all — плюс MPD/громкость/приветствие",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """Точка входа ``python -m radio.init``. Всегда возвращает 0."""
    try:
        args = _parse_args(argv)
    except SystemExit:
        return 0
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001 - конфиг может отсутствовать
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        logging.getLogger(__name__).error("init: не удалось загрузить конфиг: %s", exc)
        return 0

    try:
        setup_logging(cfg, LOG_NAME)
    except Exception:  # noqa: BLE001
        pass

    try:
        runner = InitRunner(cfg, stage=args.stage)
        runner.run()
    except Exception:  # noqa: BLE001 - наружу не выпускаем ничего
        log.exception("init: непредвиденная ошибка")
    return 0


if __name__ == "__main__":
    sys.exit(main())
