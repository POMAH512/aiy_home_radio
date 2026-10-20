"""Озвучка через gTTS с кешем по sha256 и ducking'ом через PulseAudio.

Текст синтезируется онлайн (gTTS) и сохраняется в кеш как
``<sha256(text)>.mp3``. Синтез выполняется с повторами и ограничением времени
(см. :mod:`radio.netutil`).

Воспроизведение файлов (озвучка, джинглы, бипы) идёт через единый robust-плеер:
по умолчанию ``ffmpeg``, который отдаёт сырой PCM в ``pacat`` (нативный клиент
libpulse дренит буфер при EOF — хвост не обрезается и нет провалов на
voiceHAT), затем ``ffplay``, затем ``paplay``, затем ``aplay``. Каждый
запуск ограничен таймаутом, поэтому проигрывание не может «зависнуть». На время
объявления приглушается sink-ВХОД MPD (его ``application.name``) через
``pactl set-sink-input-volume`` и восстанавливается после; глобальный sink не
трогаем (иначе тише становится и само объявление). gTTS импортируется лениво.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional, Set

from . import netutil
from .config import AudioConfig, NetConfig
from .tone import parse_sink_input
from .vlc_player import VlcSamplePlayer

log = logging.getLogger(__name__)

#: Допустимые символы для «произносимого» текста (защита от мусора).
_SAFE_TEXT_RE = re.compile(r"\s+")

#: Плееры в порядке предпочтения для режима ``auto``.
#: ``ffmpeg`` первым: он отдаёт PCM в ``pacat`` (libpulse дренит буфер при EOF).
_PLAYER_CANDIDATES = ("ffmpeg", "ffplay", "paplay", "aplay")

#: Параметры PCM-потока ``ffmpeg -> pacat``: частота, каналы, формат.
#: Частота фиксирована 48000 (как у ``aresample``), чтобы длина пада в сэмплах
#: и ``--latency-msec`` совпадали с реальным потоком.
_PCM_RATE = 48000
_PCM_CHANNELS = 2
_PCM_FORMAT = "s16le"

#: Предохранительный потолок проигрывания, сек (когда длительность неизвестна).
#: Щедрый: длинные фразы (погода и т.п.) не должны обрываться по таймауту.
_PLAY_TIMEOUT_CAP = 180.0

#: Минимальный лимит проигрывания, сек.
_PLAY_TIMEOUT_MIN = 5.0

#: Запас к длительности файла при расчёте лимита, сек.
_PLAY_TIMEOUT_MARGIN = 5.0

#: Хвостовой «пад» (тишина после конца аудио), мс — ГАРАНТИЯ против сброса
#: буфера PulseAudio: при закрытии потока PA выбрасывает ещё не отданный буфер
#: (до ~1.9 с). Пад в аудиопотоке теряется вместо последних сэмплов/слов.
#: 1200 мс — компромисс «слышно целиком / не слишком долго». Пад — нижняя
#: граница ожидания и после успешного дренажа (см. :meth:`TTS._wait_after_player`).
#: Заменяется ``audio.play_pad_ms`` (env ``RADIO_AUDIO_PLAY_PAD_MS``).
_PLAY_PAD_MS = 1200
#: Как часто опрашивать исчезновение sink-input при дренаже PA, сек.
_DRAIN_POLL = 0.05
#: Верхний предел ожидания дренажа PA, сек.
_DRAIN_MAX = 3.0
#: Плееры, которые выводят звук через PulseAudio (sink-input ищется по pid).
_PULSE_PLAYERS = ("ffmpeg", "ffplay", "paplay", "parec")

#: Затухание в конце ИСХОДНОГО аудио, мс: короткий fade-out убирает резкий шаг
#: последнего сэмпла (щелчок) у коротких джинглов/бипов. Для коротких файлов
#: (и при неизвестной длительности) делается реверсом:
#: ``areverse,afade=t=in:st=0:d=<fade>,areverse`` — длительность файла не нужна
#: (mp3-заголовок может врать: у ``r2d2.mp3`` заявлено 1.2016 с, а декодируется
#: 0.993 с). Для длинных (``> _REVERSE_FADE_MAX_S``) — ``afade=t=out:st=...``.
#: ``0`` выключает. Заменяется ``audio.play_fade_ms`` (env
#: ``RADIO_AUDIO_PLAY_FADE_MS``).
_PLAY_FADE_MS = 40

#: Порог (сек), до которого fade-out ставится реверсом, а не по длительности:
#: для коротких сэмплов цена ``areverse`` — единицы мс и весь файл в памяти.
_REVERSE_FADE_MAX_S = 3.0

#: Таймаут вызова ffprobe, сек.
_FFPROBE_TIMEOUT = 5.0

#: Громкость в процентах из вывода ``pactl``.
_VOLUME_RE = re.compile(r"(\d+)%")

#: Заголовок блока sink-input в выводе ``pactl list sink-inputs``.
_SINK_INPUT_RE = re.compile(r"Sink Input #(\d+)")

#: Порог (в символах) короткой фразы: только такие кладём в библиотеку сэмплов.
#: Длинные фразы (приветствие, погода целиком и т.п.) НЕ кешируются.
SHORT_PHRASE_MAX_LEN = 40


def should_cache(text: str) -> bool:
    """Кешировать ли фразу: да для коротких (< :data:`SHORT_PHRASE_MAX_LEN`).

    Длина считается по уже нормализованному тексту (как в :meth:`TTS.synthesize`).
    """
    return 0 < len(text) < SHORT_PHRASE_MAX_LEN


def parse_sink_input_index(text: str, app_name: str) -> Optional[int]:
    """Индекс sink-input с ``application.name == app_name`` (или ``None``).

    Разбирает вывод ``pactl list sink-inputs``: блоки разделены заголовками
    ``Sink Input #<idx>``; ищем блок, в котором встречается строка
    ``application.name = "<app_name>"``.
    """
    if not app_name:
        return None
    marker = f'"{app_name}"'
    current: Optional[int] = None
    for line in (text or "").splitlines():
        header = _SINK_INPUT_RE.search(line)
        if header:
            current = int(header.group(1))
            continue
        if current is None:
            continue
        if "application.name" in line and marker in line:
            return current
    return None


def parse_sink_input_volume(text: str, index: int) -> Optional[int]:
    """Громкость sink-input ``index`` в процентах (или ``None``).

    Разбирает вывод ``pactl list sink-inputs`` (C-локаль: заголовок
    ``Sink Input #<n>``). Возвращает процент из ПЕРВОЙ строки нужного блока,
    начинающейся (в нижнем регистре, без пробелов) с ``volume:``. ``None`` —
    блока с таким индексом нет либо в нём нет строки громкости.
    """
    current: Optional[int] = None
    for line in (text or "").splitlines():
        header = _SINK_INPUT_RE.search(line)
        if header:
            current = int(header.group(1))
            continue
        if current != index:
            continue
        stripped = line.strip().lower()
        if stripped.startswith("volume:"):
            match = _VOLUME_RE.search(line)
            if match:
                return int(match.group(1))
    return None


def _c_locale_env() -> dict:
    """Копия ``os.environ`` с локалью, принудительно выставленной в ``C``.

    Pi наследует ``LC_ALL=ru_RU.UTF-8``/``LANG=ru_RU.UTF-8``; из-за этого ``pactl``
    печатает ЛОКАЛИЗОВАННЫЕ ключи (``Поток данных #16`` вместо ``Sink Input #16``)
    и ломает англо-ключевые парсеры. Значение ПРИСВАИВАЕМ (не ``setdefault``):
    переменные уже есть в окружении — ``setdefault`` не помогал. См. тот же
    приём в ``init._default_run``.
    """
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


class TTSError(Exception):
    """Ошибка синтеза или воспроизведения озвучки."""


def text_hash(text: str, lang: str = "ru") -> str:
    """sha256-хеш текста (с языком), используется как имя файла кеша."""
    digest = hashlib.sha256(f"{lang}:{text}".encode("utf-8")).hexdigest()
    return digest


def cache_filename(text: str, lang: str = "ru") -> str:
    """Имя файла кеша для текста."""
    return f"{text_hash(text, lang)}.mp3"


def resolve_player(preference: str = "auto") -> Optional[str]:
    """Возвращает доступный плеер или ``None``.

    ``preference`` равное ``auto`` (или пустое) — первый доступный из
    ``ffmpeg`` → ``ffplay`` → ``paplay`` → ``aplay`` (ffmpeg первым: его
    pulse-вывод дожимает буфер при закрытии, хвост не обрезается). Иначе
    используется заданный плеер, если он есть в PATH.
    """
    if preference and preference != "auto":
        return preference if shutil.which(preference) else None
    for name in _PLAYER_CANDIDATES:
        if shutil.which(name):
            return name
    return None


def _pulse_device(device: Optional[str]) -> str:
    """PA-устройство для ffmpeg ``-f pulse``.

    ``@DEFAULT_SINK@`` (конфиг-синтаксис pactl) и пустое значение → ``default``
    (ffmpeg ждёт имя устройства/``default``, а не ``@DEFAULT_SINK@``). Реальное
    имя sink (напр. ``alsa_output....stereo-fallback``) возвращается как есть.
    """
    if not device or str(device).startswith("@"):
        return "default"
    return str(device)


def _play_pad_seconds(pad_ms: Optional[int] = None) -> float:
    """Длительность хвостового пада в секундах (``None`` → :data:`_PLAY_PAD_MS`)."""
    ms = _PLAY_PAD_MS if pad_ms is None else int(pad_ms)
    return max(0, ms) / 1000.0


def _play_fade_seconds(fade_ms: Optional[int] = None) -> float:
    """Длительность затухания в конце аудио, сек (``None`` → :data:`_PLAY_FADE_MS`).

    Отрицательные значения обнуляются (``0.0`` = затухание выключено).
    """
    ms = _PLAY_FADE_MS if fade_ms is None else int(fade_ms)
    return max(0, ms) / 1000.0


def build_play_command(
    player: str,
    path: Path,
    volume: Optional[int] = None,
    device: Optional[str] = None,
    pad_ms: Optional[int] = None,
    fade_ms: Optional[int] = None,
    duration: Optional[float] = None,
    start_delay_ms: Optional[int] = None,
) -> List[str]:
    """Собирает команду проигрывания для выбранного плеера.

    ``ffmpeg`` (авто-выбор) НЕ пишет в PulseAudio напрямую (muxer ``-f pulse``
    теряет звук на voiceHAT): он отдаёт сырой PCM в stdout
    (``-f s16le -ac 2 -ar 48000 -``), а вызывающий код соединяет его с
    ``pacat`` (см. :func:`build_pacat_command` и
    :meth:`TTS._run_pipeline`). Цепочка ``-af`` строится В ЭТОМ порядке:

    1. ``volume=<factor>`` — только если задана громкость (0..100 → 0.00..1.00);
    2. ``aresample=48000`` — детерминированная частота, чтобы длина пада была
       ровно ``48000 * pad_s`` сэмплов;
    3. ``adelay=<d>|<d>`` — короткая тишина в начале (только если ``d`` > 0),
       чтобы PulseAudio успел открыть поток до первых сэмплов речи: иначе
       начало фразы «съедается» на старте sink-input;
    4. затухание в конце ИСХОДНОГО аудио — убирает резкий шаг последнего
       сэмпла (щелчок). Для КОРОТКИХ файлов (``duration`` известна и
       ``<= _REVERSE_FADE_MAX_S``) и при ``duration is None`` используется
       реверс: ``areverse,afade=t=in:st=0:d=<fade>,areverse`` — позиция конца
       не зависит от длительности (у mp3 заголовок может врать, и
       ``afade=t=out:st=...`` тогда не срабатывает). Для длинных файлов
       (``> _REVERSE_FADE_MAX_S``) — прежний ``afade=t=out:st=<duration-fade>:
       d=<fade>``: декодировать минуты в память ради 40 мс не нужно;
    5. ``apad=pad_len=<N>`` — тишина после конца аудио. ``pacat`` дренит буфер
       при EOF, поэтому пад здесь — страховка от обрезки последних сэмплов.
       Используется ТОЛЬКО ``pad_len``: у ffmpeg 4.1.6 на устройстве нет
       ``pad_dur``/``whole_dur`` (падение при запуске).

    ``pad_ms`` — длина пада в мс (``None`` → :data:`_PLAY_PAD_MS`);
    ``fade_ms`` — длина затухания в мс (``None`` → :data:`_PLAY_FADE_MS`, ``0``
    выключает затухание); ``duration`` — длительность файла, сек (для коротких
    файлов не используется, см. п.4); ``start_delay_ms`` — тишина в начале, мс
    (``None``/``0`` — без задержки); ``device`` — оставлен для совместимости
    вызовов и в ffmpeg-пути игнорируется (устройство задаёт ``pacat``/дефолт
    PulseAudio). Для ``ffplay``/``paplay``/``aplay`` команда прежняя.
    """
    target = str(path)
    if player == "ffmpeg":
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            target,
        ]
        filters: List[str] = []
        if volume is not None:
            filters.append(f"volume={max(0, min(100, int(volume))) / 100:.2f}")
        filters.append(f"aresample={_PCM_RATE}")
        delay_ms = max(0, int(start_delay_ms)) if start_delay_ms is not None else 0
        if delay_ms > 0:
            filters.append(f"adelay={delay_ms}|{delay_ms}")
        fade_s = _play_fade_seconds(fade_ms)
        if fade_s > 0:
            known = float(duration) if duration is not None else None
            if known is None or known <= _REVERSE_FADE_MAX_S:
                # Длительность для коротких сэмплов ненадёжна (mp3-заголовок
                # врёт) — гасим хвост реверсом, не вычисляя позицию конца.
                filters += [
                    "areverse",
                    f"afade=t=in:st=0:d={fade_s:.3f}",
                    "areverse",
                ]
            elif known > fade_s:
                start = max(0.0, known - fade_s)
                filters.append(f"afade=t=out:st={start:.3f}:d={fade_s:.3f}")
        pad_len = int(_PCM_RATE * _play_pad_seconds(pad_ms))
        filters.append(f"apad=pad_len={pad_len}")
        command += [
            "-af",
            ",".join(filters),
            "-f",
            _PCM_FORMAT,
            "-ac",
            str(_PCM_CHANNELS),
            "-ar",
            str(_PCM_RATE),
            "-",
        ]
        return command
    if player == "ffplay":
        command = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error"]
        if volume is not None:
            command += ["-volume", str(max(0, min(100, int(volume))))]
        command.append(target)
        return command
    if player == "paplay":
        return ["paplay", target]
    if player == "aplay":
        return ["aplay", "-q", target]
    return [player, target]


def build_pacat_command(latency_ms: Optional[int] = None) -> List[str]:
    """Команда ``pacat``: приём сырого PCM из stdin и вывод в PulseAudio.

    Нативный клиент libpulse дренит буфер при EOF (в отличие от muxer
    ``-f pulse`` в ffmpeg и aout libvlc, которые на voiceHAT теряют звук).
    ``latency_ms`` > 0 добавляет ``--latency-msec N``; ``0``/``None`` — не
    передаём (дефолт PulseAudio).
    """
    command = [
        "pacat",
        "--playback",
        "--raw",
        f"--format={_PCM_FORMAT}",
        f"--rate={_PCM_RATE}",
        f"--channels={_PCM_CHANNELS}",
    ]
    if latency_ms is not None:
        try:
            value = int(latency_ms)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            command += ["--latency-msec", str(value)]
    return command


def build_sample_pipeline(
    path: Path,
    volume: Optional[int] = None,
    pad_ms: Optional[int] = None,
    fade_ms: Optional[int] = None,
    duration: Optional[float] = None,
    start_delay_ms: Optional[int] = None,
    latency_ms: Optional[int] = None,
) -> tuple:
    """Пара команд ``(ffmpeg, pacat)`` для проигрывания сэмпла.

    ``ffmpeg`` декодирует файл, применяет фильтры и пишет PCM в stdout;
    ``pacat`` читает этот поток из stdin (см. :meth:`TTS._run_pipeline`).
    Перенаправление ``ffmpeg.stdout -> pacat.stdin`` делает вызывающий код.
    """
    ffmpeg_command = build_play_command(
        "ffmpeg",
        path,
        volume=volume,
        pad_ms=pad_ms,
        fade_ms=fade_ms,
        duration=duration,
        start_delay_ms=start_delay_ms,
    )
    return ffmpeg_command, build_pacat_command(latency_ms)


def _ffprobe_duration(path: Path) -> Optional[float]:
    """Длительность медиафайла через ``ffprobe`` (если он доступен)."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=_FFPROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        value = float((result.stdout or "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _playback_limit(
    duration: Optional[float],
    cap: float = _PLAY_TIMEOUT_CAP,
    pad_ms: Optional[int] = None,
) -> float:
    """Лимит проигрывания по УЖЕ известной длительности (без ffprobe).

    ``duration is None`` — длительность неизвестна: возвращаем ``cap``
    (минимум :data:`_PLAY_TIMEOUT_MIN`). Иначе — ``duration + margin + pad``,
    не урезая сверху ``cap``: длинные фразы (погода) не должны обрываться.
    """
    if duration is None:
        base = float(cap) if cap and float(cap) > 0 else _PLAY_TIMEOUT_CAP
        return max(_PLAY_TIMEOUT_MIN, base)
    return max(
        _PLAY_TIMEOUT_MIN,
        float(duration) + _PLAY_TIMEOUT_MARGIN + _play_pad_seconds(pad_ms),
    )


def playback_timeout(
    path: Path,
    cap: float = _PLAY_TIMEOUT_CAP,
    pad_ms: Optional[int] = None,
) -> float:
    """Лимит проигрывания: длительность + запас + хвостовой пад.

    Для ИЗВЕСТНОЙ длительности лимит не урезается сверху ``cap`` (иначе длинные
    фразы, напр. погода, обрывались бы по таймауту): возвращаем
    ``duration + margin + pad``. ``audio.play_timeout`` — явный потолок для
    СЛУЧАЯ НЕИЗВЕСТНОЙ длительности (ffprobe не дал ответа), по умолчанию
    щедрый :data:`_PLAY_TIMEOUT_CAP`. Ниже :data:`_PLAY_TIMEOUT_MIN` не опускаемся.

    Если длительность уже известна вызывающему (``play_file``), используйте
    :func:`_playback_limit`: это избавляет от повторного запуска ffprobe
    (~0.5 с на Pi) перед каждым сэмплом.
    """
    return _playback_limit(_ffprobe_duration(path), cap, pad_ms)


class TTS:
    """Синтез и воспроизведение озвучки поверх работающего радио."""

    def __init__(
        self,
        audio: AudioConfig,
        cache_dir: Path,
        net: Optional[NetConfig] = None,
    ) -> None:
        self.audio = audio
        self.cache_dir = Path(cache_dir)
        self.net = net or NetConfig()
        #: Временные файлы длинных (некешируемых) фраз: удаляются после проигрывания.
        self._transient: Set[Path] = set()
        #: Диагностика последнего синтеза: ``(секунды, кеш?, текст)``.
        self._last_synth: Optional[tuple] = None
        #: libvlc-плеер сэмплов: только при ``audio.sample_player == "vlc"`` и
        #: доступном libvlc. ``None`` → прежний ffmpeg-путь (дренаж PA + пад).
        self._vlc: Optional[VlcSamplePlayer] = self._make_vlc_player()

    def _make_vlc_player(self) -> Optional[VlcSamplePlayer]:
        """Создаёт VLC-плеер, если он выбран в конфиге и реально доступен."""
        choice = str(getattr(self.audio, "sample_player", "vlc") or "").strip().lower()
        if choice != "vlc":
            log.debug("TTS: движок сэмплов %r — VLC не используется", choice)
            return None
        try:
            player = VlcSamplePlayer()
        except Exception as exc:  # noqa: BLE001 - без libvlc живём на ffmpeg
            log.warning("TTS: VLC недоступен (%s) — фолбэк на ffmpeg", exc)
            return None
        if not player.available():
            log.warning(
                "TTS: VLC недоступен (%s) — фолбэк на ffmpeg",
                getattr(player, "error", None) or "нет libvlc",
            )
            return None
        log.info("TTS: сэмплы играет libvlc (audio.sample_player=vlc)")
        return player

    # --- синтез ----------------------------------------------------------

    def cache_path(self, text: str) -> Path:
        """Путь к файлу кеша для текста (может ещё не существовать)."""
        return self.cache_dir / cache_filename(text)

    def synthesize(self, text: str, lang: str = "ru") -> Path:
        """Синтезирует текст в mp3 и возвращает путь к файлу.

        Короткие фразы (< :data:`SHORT_PHRASE_MAX_LEN` символов) кладутся в
        библиотеку сэмплов (``cache_dir``) под детерминированным именем
        ``<sha256(text)>.mp3``; при следующем запросе они берутся из неё БЕЗ
        обращения к gTTS (быстрая проверка существования файла). Длинные фразы
        НЕ кешируются: синтезируются каждый раз во временный файл, который
        удаляется после проигрывания (см. :meth:`play_file`).

        Сетевой синтез повторяется с ограничением времени; при исчерпании
        попыток поднимается :class:`TTSError`. Частичные/битые файлы в кеш
        не попадают.
        """
        text = _SAFE_TEXT_RE.sub(" ", str(text)).strip()
        if not text:
            raise TTSError("Пустой текст для озвучки")

        started = time.monotonic()
        cached = self.cache_path(text)
        if should_cache(text) and cached.is_file() and cached.stat().st_size > 0:
            self._remember_synthesis(started, True, text)
            return cached

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        if should_cache(text):
            target: Optional[Path] = cached
            tmp_path = target.with_suffix(".mp3.part")
        else:
            # Длинная фраза: в библиотеку сэмплов не кладём — пишем во временный
            # файл вне кеша, он будет удалён после проигрывания.
            handle, name = tempfile.mkstemp(prefix="tts_", suffix=".mp3")
            os.close(handle)
            target = None
            tmp_path = Path(name)

        try:
            netutil.retry(
                lambda: self._synthesize_attempt(text, lang, tmp_path),
                attempts=self.net.attempts,
                backoff=self.net.backoff,
                timeout=self.net.timeout,
                description="синтез gTTS",
            )
        except netutil.RetryError as exc:
            tmp_path.unlink(missing_ok=True)
            raise TTSError(
                f"Не удалось синтезировать озвучку за {self.net.attempts} попыток"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - прочие сбои синтеза
            tmp_path.unlink(missing_ok=True)
            raise TTSError(f"Не удалось синтезировать озвучку: {exc}") from exc

        try:
            if tmp_path.stat().st_size <= 0:
                raise TTSError("Синтез вернул пустой файл")
        except OSError as exc:
            raise TTSError("Синтез не создал файл озвучки") from exc

        if target is None:
            self._transient.add(tmp_path)
            self._remember_synthesis(started, False, text)
            return tmp_path
        tmp_path.replace(target)
        self._remember_synthesis(started, False, text)
        return target

    def _remember_synthesis(
        self, started: float, cache_hit: bool, text: str
    ) -> None:
        """Запоминает длительность синтеза для сводного DEBUG-лога в play_file."""
        self._last_synth = (time.monotonic() - started, cache_hit, text)

    def _log_playback_timing(self, play_elapsed: float) -> None:
        """Пишет фазы «синтез + проигрыш» и INFO при суммарно > 2 с."""
        synth = self._last_synth
        self._last_synth = None
        if synth is None:
            log.debug("TTS: проигрыш %.2f с", play_elapsed)
            return
        synth_elapsed, cache_hit, text = synth
        log.debug(
            "TTS: синтез %.2f с (%s), проигрыш %.2f с",
            synth_elapsed,
            "кеш" if cache_hit else "gTTS",
            play_elapsed,
        )
        total = synth_elapsed + play_elapsed
        if total > 2.0:
            log.info("TTS: медленная озвучка %.2f с (%r)", total, text)

    def _synthesize_attempt(self, text: str, lang: str, tmp_path: Path) -> None:
        """Одна попытка синтеза с ограничением сокета по умолчанию."""
        import socket

        from gtts import gTTS

        previous = socket.getdefaulttimeout()
        socket.setdefaulttimeout(self.net.timeout)
        try:
            try:
                engine = gTTS(text=text, lang=lang, timeout=self.net.timeout)
            except TypeError:
                # Старые версии gTTS без параметра timeout.
                engine = gTTS(text=text, lang=lang)
            engine.save(str(tmp_path))
        finally:
            socket.setdefaulttimeout(previous)

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise TTSError("gTTS сохранил пустой файл")

    # --- воспроизведение -------------------------------------------------

    def speak(
        self,
        text: str,
        duck: bool = True,
        volume: Optional[int] = None,
        wait_pad: bool = True,
    ) -> None:
        """Озвучивает текст: СНАЧАЛА синтез, ЗАТЕМ (опционально) дукинг и игра.

        ``volume`` — громкость объявления (0..100); ``None`` — использовать
        ``audio.player_volume``. ``wait_pad=False`` — не ждать хвостовой пад
        после конца фразы (нужно, когда следующая часть приветствия идёт следом).

        Порядок важен: пока gTTS синтезирует (это долго), музыка играет как
        обычно — пауза/дукинг наступают уже после готовности сэмпла.
        """
        path = self.synthesize(text)
        self.play_file(path, duck=duck, volume=volume, wait_pad=wait_pad)

    def prepare(self, text: str) -> Optional[Path]:
        """Готовит фразу в кеше БЕЗ проигрывания (``None`` при сбое синтеза).

        Нужно для фраз, которые должны звучать мгновенно по событию (например,
        предупреждение и «Выключение» при удержании кнопки): gTTS вызывается
        заранее, а на месте играется уже готовый файл через
        :meth:`play_prepared`.
        """
        try:
            path = self.synthesize(text)
        except TTSError as exc:
            log.warning("Не удалось подготовить фразу %r: %s", text, exc)
            return None
        # prepare — только прогрев кеша: не приписываем его время следующему play_file.
        self._last_synth = None
        return path

    def play_prepared(self, path, duck: bool = True) -> None:
        """Играет заранее подготовленный файл (без синтеза gTTS)."""
        self.play_file(Path(path), duck=duck)

    def play_file(
        self,
        path: Path,
        duck: bool = False,
        volume: Optional[int] = None,
        wait_pad: bool = True,
        pad_ms: Optional[int] = None,
    ) -> None:
        """Проигрывает аудиофайл (mp3/ogg/wav) через выбранный движок.

        Движок выбирает ``audio.sample_player``:

        - ``vlc`` (по умолчанию) — libvlc, если он доступен: ждём событие
          ``MediaPlayerEndReached`` (реальный конец звука), затем выдерживаем
          ``audio.sample_tail_ms`` явной тишины. Никаких ``areverse/adelay/
          apad`` и пада 1200 мс: буфер PA уже отдан libvlc;
        - ``ffmpeg`` (или VLC недоступен) — ``ffmpeg | pacat``: ffmpeg отдаёт
          PCM в stdout, нативный ``pacat`` дренит буфер при EOF; после обоих
          процессов — ``audio.sample_tail_ms``. Если ffmpeg нет, работают
          ``ffplay``/``paplay``/``aplay`` прежним путём с дренажом PA и падом
          ``audio.play_pad_ms``.

        Ducking/пауза MPD остаются обёрткой СНАРУЖИ воспроизведения: музыка
        приглушается/паузится до вызова движка и восстанавливается ТОЛЬКО
        после возврата (для VLC — после события конца и хвостовой тишины).
        Иначе ``control._with_pause`` снимает паузу MPD, а ``_DuckContext``
        возвращает громкость музыки раньше времени — последние слова затираются.
        Временный файл некешируемой (длинной) фразы удаляется после проигрывания.

        ``pad_ms``/``wait_pad`` действуют только на ffmpeg-путь (в VLC-пути пада
        нет; хвост задаёт ``audio.sample_tail_ms``).
        """
        path = Path(path)
        if not path.is_file():
            raise TTSError(f"Аудиофайл не найден: {path}")

        duration = _ffprobe_duration(path)
        started = time.monotonic()
        try:
            if self._vlc is not None and self._vlc.available():
                if duck:
                    with self._ducked():
                        self._play_via_vlc(path, duration, volume)
                else:
                    self._play_via_vlc(path, duration, volume)
                return

            # --- ffmpeg/ffplay/paplay: прежний путь с дренажом PA и падом ---
            self._play_via_ffmpeg(
                path, duration, duck, volume, wait_pad, pad_ms, started
            )
        finally:
            self._log_playback_timing(time.monotonic() - started)
            self._discard_transient(path)

    def _play_via_vlc(
        self,
        path: Path,
        duration: Optional[float],
        volume: Optional[int],
    ) -> None:
        """Играет файл через libvlc и выдерживает ``audio.sample_tail_ms``.

        libvlc отдаёт ``EndReached`` после реального конца, поэтому пад не
        нужен. При сбое/таймауте VLC не переигрываем через ffmpeg (звук мог
        уже прозвучать) — только предупреждаем.
        """
        player = self._vlc
        if player is None:  # защита от гонки с close()
            return
        timeout = self._vlc_timeout(duration)
        ok = False
        try:
            ok = player.play(path, volume=volume, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - libvlc не должен ронять TTS
            log.warning("VLC: сбой воспроизведения %s: %s", Path(path).name, exc)
        if not ok:
            log.warning("VLC: сэмпл %s не доиграл", Path(path).name)
            return
        tail_ms = max(0, int(getattr(self.audio, "sample_tail_ms", 250) or 0))
        if tail_ms:
            time.sleep(tail_ms / 1000.0)

    def _vlc_timeout(self, duration: Optional[float]) -> float:
        """Лимит ожидания VLC: длительность + 5 с (или прежний cap)."""
        if duration:
            return float(duration) + _PLAY_TIMEOUT_MARGIN
        cap = getattr(self.audio, "play_timeout", None)
        try:
            limit = float(cap) if cap else _PLAY_TIMEOUT_CAP
        except (TypeError, ValueError):
            limit = _PLAY_TIMEOUT_CAP
        return max(_PLAY_TIMEOUT_MIN, limit)

    def _play_via_ffmpeg(
        self,
        path: Path,
        duration: Optional[float],
        duck: bool,
        volume: Optional[int],
        wait_pad: bool,
        pad_ms: Optional[int],
        started: float,
    ) -> None:
        """FFmpeg-движок: ``ffmpeg | pacat`` для ffmpeg, прежний путь иначе.

        Для ``ffmpeg`` используется пара процессов (декодер → нативный
        libpulse-клиент): muxer ``-f pulse`` терял звук на voiceHAT. Для
        ``ffplay``/``paplay``/``aplay`` остаётся прежний одиночный запуск с
        дренажом PA и падом.
        """
        player = resolve_player(self.audio.player)
        if player is None:
            raise TTSError(
                "Не найден аудиопроигрыватель (нужен ffmpeg, ffplay, paplay "
                "или aplay; можно задать audio.player)"
            )

        chosen_volume = volume if volume is not None else self.audio.player_volume
        pad = pad_ms if pad_ms is not None else getattr(self.audio, "play_pad_ms", None)
        fade_ms = getattr(self.audio, "play_fade_ms", None)
        start_delay_ms = getattr(self.audio, "start_delay_ms", 150)

        if player == "ffmpeg":
            self._play_via_pacat(
                path, duration, duck, chosen_volume, wait_pad, pad, fade_ms,
                start_delay_ms,
            )
            return

        command = build_play_command(
            player,
            path,
            chosen_volume,
            getattr(self.audio, "sink", None),
            pad,
            fade_ms,
            duration=duration,
            start_delay_ms=start_delay_ms,
        )
        timeout = playback_timeout(path, self.audio.play_timeout, pad_ms=pad)

        if duck:
            # Ждём внутри ducking-контекста: музыка должна оставаться
            # приглушённой до реального конца объявления.
            with self._ducked():
                self._run_then_wait(
                    command, timeout, duration, pad, started, wait_pad
                )
        else:
            self._run_then_wait(
                command, timeout, duration, pad, started, wait_pad
            )

    def _play_via_pacat(
        self,
        path: Path,
        duration: Optional[float],
        duck: bool,
        volume: Optional[int],
        wait_pad: bool,
        pad_ms: Optional[int],
        fade_ms: Optional[int],
        start_delay_ms: Optional[int],
    ) -> None:
        """Играет через ``ffmpeg | pacat`` и ждёт реального конца.

        ``pacat`` при EOF сам дренит буфер PulseAudio, поэтому после
        завершения ОБОИХ процессов добавляется только ``audio.sample_tail_ms``
        (явная тишина для снятия ducking). Никакого опроса sink-input не нужно.
        """
        latency_ms = getattr(self.audio, "sample_latency_ms", None)
        ffmpeg_command, pacat_command = build_sample_pipeline(
            path,
            volume=volume,
            pad_ms=pad_ms,
            fade_ms=fade_ms,
            duration=duration,
            start_delay_ms=start_delay_ms,
            latency_ms=latency_ms,
        )
        timeout = _playback_limit(duration, self.audio.play_timeout, pad_ms=pad_ms)

        def run() -> None:
            if not self._run_pipeline(ffmpeg_command, pacat_command, timeout):
                return
            tail_ms = max(0, int(getattr(self.audio, "sample_tail_ms", 250) or 0))
            if wait_pad and tail_ms:
                time.sleep(tail_ms / 1000.0)

        if duck:
            with self._ducked():
                run()
        else:
            run()

    def _run_pipeline(
        self,
        ffmpeg_command: List[str],
        pacat_command: List[str],
        timeout: Optional[float] = None,
    ) -> bool:
        """Запускает ``ffmpeg | pacat``: PCM из stdout первого в stdin второго.

        Возвращает ``True`` при успехе. Ошибка ``pacat`` — warning и ``False``
        (звук мог не пойти, но не роняем поток объявлений); ошибка/таймаут
        ``ffmpeg`` — :class:`TTSError`. Оба процесса всегда дожидаются и
        переиспользуются (без зомби), PIPE закрывается сразу после запуска
        ``pacat``.
        """
        ffmpeg_proc = None
        pacat_proc = None
        try:
            try:
                ffmpeg_proc = subprocess.Popen(
                    ffmpeg_command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise TTSError(
                    f"Команда не найдена: {ffmpeg_command[0]}"
                ) from exc
            except OSError as exc:
                raise TTSError(
                    f"Не удалось запустить {ffmpeg_command[0]}: {exc}"
                ) from exc

            try:
                pacat_proc = subprocess.Popen(
                    pacat_command,
                    stdin=ffmpeg_proc.stdout,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise TTSError(
                    f"Команда не найдена: {pacat_command[0]}"
                ) from exc
            except OSError as exc:
                raise TTSError(
                    f"Не удалось запустить {pacat_command[0]}: {exc}"
                ) from exc
            finally:
                # У pacat свой дескриптор stdin; родительская копия не нужна.
                stream = getattr(ffmpeg_proc, "stdout", None)
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

            deadline = (
                None if timeout is None else time.monotonic() + float(timeout)
            )
            ffmpeg_status = self._wait_pipeline_process(ffmpeg_proc, deadline)
            pacat_status = self._wait_pipeline_process(pacat_proc, deadline)

            if ffmpeg_status == "timeout" or pacat_status == "timeout":
                limit = f"{timeout:.0f} с" if timeout else "без лимита"
                raise TTSError(
                    f"Проигрывание превысило лимит {limit} (ffmpeg|pacat)"
                )

            if getattr(pacat_proc, "returncode", 0):
                detail = self._process_stderr(pacat_proc) or str(
                    pacat_proc.returncode
                )
                log.warning(
                    "TTS: pacat завершился с ошибкой (%s) — звук сэмпла потерян",
                    detail,
                )
                return False

            if getattr(ffmpeg_proc, "returncode", 0):
                detail = self._process_stderr(ffmpeg_proc) or str(
                    ffmpeg_proc.returncode
                )
                raise TTSError(
                    f"Ошибка воспроизведения (ffmpeg): {detail}"
                )
            return True
        finally:
            for process in (ffmpeg_proc, pacat_proc):
                if process is not None and process.poll() is None:
                    self._kill_pipeline_process(process)

    def _wait_pipeline_process(self, process, deadline: Optional[float]) -> str:
        """Ждёт процесс до общего дедлайна; ``ok``/``timeout`` (с kill)."""
        if deadline is None:
            process.wait()
            return "ok"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._kill_pipeline_process(process)
            return "timeout"
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            self._kill_pipeline_process(process)
            return "timeout"
        return "ok"

    def _kill_pipeline_process(self, process) -> None:
        """Убивает процесс и обязательно дожидается его (без зомби)."""
        try:
            process.kill()
        except Exception:  # noqa: BLE001 - процесс мог уже умереть
            pass
        try:
            process.wait()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _process_stderr(process) -> str:
        """Последняя строка stderr процесса (``""``, если прочитать нельзя)."""
        stream = getattr(process, "stderr", None)
        if stream is None:
            return ""
        try:
            text = stream.read()
        except Exception:  # noqa: BLE001
            return ""
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        lines = str(text or "").strip().splitlines()
        return lines[-1] if lines else ""

    def _run_then_wait(
        self,
        command: List[str],
        timeout: Optional[float],
        duration: Optional[float],
        pad_ms: Optional[int],
        started: float,
        wait_pad: bool = True,
    ) -> None:
        """Запускает плеер и дожидается реального конца звука.

        Плеер (ffmpeg/ffplay/paplay) возвращается, как только закончился вход,
        но PulseAudio ещё отдаёт выходной буфер. Если плеер пишет в PA, ищем его
        sink-input по pid и ждём исчезновения из ``pactl list short sink-inputs``
        (опрос ~50 мс, предел ``min(3 с, duration+1 с)``). Если sink-input не
        найден или pactl недоступен — откатываемся на прежний ``duration + pad``.
        Ждём и при ошибке плеера (``finally``).
        """
        process = None
        try:
            process = self._run(command, timeout)
        finally:
            self._wait_after_player(
                command,
                process,
                timeout,
                duration,
                pad_ms,
                started,
                wait_pad,
            )

    def _wait_after_player(
        self,
        command: List[str],
        process,
        timeout: Optional[float],
        duration: Optional[float],
        pad_ms: Optional[int],
        started: float,
        wait_pad: bool,
    ) -> None:
        """Ждёт дренаж PA, но не меньше ``duration + pad`` от старта.

        Дренаж (исчезновение sink-input) — верхняя оценка реального конца
        звука; пад — нижняя ГАРАНТИЯ: PulseAudio при закрытии потока сбрасывает
        недоигранный буфер (до ~1.9 с), поэтому даже после успешного дренажа
        досыпаем остаток до ``duration + pad``. Итог = максимум(дренаж,
        duration + pad), но не дольше ``playback_timeout``.
        """
        if duration is None:
            return
        tail = _play_pad_seconds(pad_ms) if wait_pad else 0.0
        if command and command[0] in _PULSE_PLAYERS and process is not None:
            pid = getattr(process, "pid", None)
            sink = self._pulse_sink_input_id(pid)
            if sink is not None:
                limit = min(_DRAIN_MAX, float(duration) + 1.0)
                if timeout is not None:
                    limit = min(
                        limit, max(0.0, timeout - (time.monotonic() - started))
                    )
                gone, waited = self._wait_sink_input_gone(sink, limit)
                if gone is True:
                    log.debug(
                        "TTS: дренаж PA %.2f с (sink-input #%s исчез)",
                        waited,
                        sink,
                    )
                elif gone is False:
                    log.debug(
                        "TTS: дренаж PA %.2f с (таймаут sink-input #%s)",
                        waited,
                        sink,
                    )
                else:
                    log.debug(
                        "TTS: дренаж PA недоступен (pactl), фолбэк на пад"
                    )
            else:
                log.debug("TTS: sink-input не найден — фолбэк на пад")
        else:
            log.debug("TTS: плеер без PulseAudio — фолбэк на пад")

        # Пад — нижняя граница ожидания (после любого пути выше).
        remaining = float(duration) + tail - (time.monotonic() - started)
        if timeout is not None:
            # Предел play_timeout не нарушаем.
            remaining = min(
                remaining, max(0.0, timeout - (time.monotonic() - started))
            )
        if remaining > 0:
            time.sleep(remaining)
            log.debug("TTS: пад %.2f с (после дренажа)", remaining)

    def _pulse_sink_input_id(self, pid) -> Optional[int]:
        """Id sink-input процесса ``pid`` (только при доступном pactl)."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return None
        try:
            result = self._run_mixer(["list", "sink-inputs"], timeout=2.0)
        except Exception as exc:  # noqa: BLE001 - pactl может отсутствовать
            log.debug("TTS: pactl list sink-inputs: %s", exc)
            return None
        return parse_sink_input(getattr(result, "stdout", "") or "", pid)

    def _sink_input_present(self, index: int) -> Optional[bool]:
        """Есть ли sink-input ``index`` в PulseAudio (``None`` — pactl недоступен)."""
        try:
            result = self._run_mixer(["list", "short", "sink-inputs"], timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            log.debug("TTS: pactl short sink-inputs: %s", exc)
            return None
        text = getattr(result, "stdout", "") or ""
        for line in str(text).splitlines():
            parts = line.split()
            if parts and parts[0].rstrip(":") == str(index):
                return True
        return False

    def _wait_sink_input_gone(self, index: int, limit: float):
        """Ждёт исчезновения sink-input; ``(gone|None, секунды)``."""
        began = time.monotonic()
        while True:
            present = self._sink_input_present(index)
            if present is None:
                return None, time.monotonic() - began
            if not present:
                return True, time.monotonic() - began
            remaining = limit - (time.monotonic() - began)
            if remaining <= 0:
                return False, time.monotonic() - began
            time.sleep(min(_DRAIN_POLL, remaining))

    def _discard_transient(self, path: Path) -> None:
        """Удаляет временный файл длинной фразы после проигрывания (если это он)."""
        if path not in self._transient:
            return
        self._transient.discard(path)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001 - уборка не критична
            log.debug("Не удалось удалить временный сэмпл %s: %s", path, exc)

    def play_beep(self, duck: bool = False) -> None:
        """Короткий звуковой сигнал нажатия (если задан ``beep_file``).

        Идёт через тот же robust-плеер, что и озвучка/джинглы, поэтому mp3-бипы
        (``beep.mp3``, ``Громкость-*.mp3``) декодируются даже там, где paplay
        не умеет mp3. ``duck=True`` приглушает sink (PulseAudio) на время бипа —
        так бип слышно поверх ЖИВОГО потока без MPD-паузы (ICY-сервер рвёт
        соединение при паузе).
        """
        beep = self.audio.beep_file
        if beep and Path(beep).is_file():
            self.play_file(Path(beep), duck=duck)

    def _run(self, command: List[str], timeout: Optional[float] = None):
        """Запускает проигрыватель; возвращает процесс (pid нужен для дренажа PA)."""
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError as exc:
            raise TTSError(f"Команда не найдена: {command[0]}") from exc
        except OSError as exc:
            raise TTSError(
                f"Не удалось запустить {command[0]}: {exc}"
            ) from exc
        try:
            _out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                process.kill()
            except Exception:  # noqa: BLE001 - процесс мог уже умереть
                pass
            try:
                process.communicate()
            except Exception:  # noqa: BLE001
                pass
            limit = f"{timeout:.0f} с" if timeout else "без лимита"
            raise TTSError(
                f"Проигрывание превысило лимит {limit} ({command[0]})"
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip().splitlines()
            detail = detail[-1] if detail else str(exc)
            raise TTSError(
                f"Ошибка воспроизведения ({command[0]}): {detail}"
            ) from exc
        if getattr(process, "returncode", 0):
            detail = str(err or "").strip().splitlines()
            detail = detail[-1] if detail else str(process.returncode)
            raise TTSError(
                f"Ошибка воспроизведения ({command[0]}): {detail}"
            )
        return process

    # --- ducking (sink-INPUT MPD, а не глобальный sink) ------------------

    def _mixer(self) -> str:
        return shutil.which(self.audio.mixer) or self.audio.mixer

    def _run_mixer(self, args: List[str], timeout: float = 5.0):
        """Запускает микшер (pactl) с принудительной локалью ``C``.

        Локаль обязательна: под ``ru_RU`` ``pactl`` печатает локализованные ключи и
        парсеры (``Sink Input #``) не находят нужное. Исключения не пробрасываются
        вызывающим — те сами решают, что делать с ``None``.
        """
        return subprocess.run(
            [self._mixer(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_c_locale_env(),
        )

    def find_sink_input(self) -> Optional[int]:
        """Индекс sink-input MPD в PulseAudio (по ``application.name``) или ``None``.

        ``None`` — MPD сейчас ничего не отдаёт (нет sink-input): приглушать нечего,
        это не ошибка. Локаль форсируется в ``C`` (см. :func:`_c_locale_env`),
        иначе заголовок блока локализуется и индекс не находится.
        """
        name = (getattr(self.audio, "duck_input_name", "") or "").strip()
        if not name:
            return None
        try:
            result = self._run_mixer(["list", "sink-inputs"])
        except (OSError, subprocess.SubprocessError):
            return None
        return parse_sink_input_index(result.stdout or "", name)

    def get_sink_input_volume(self, index: int) -> Optional[int]:
        """Текущая громкость sink-input в процентах или ``None`` при неудаче.

        Основной путь — разбор ``pactl list sink-inputs`` (одна команда, без лишнего
        round-trip). ``pactl get-sink-input-volume`` есть не во всех версиях PA (в
        12.2 нет: ``No valid command specified.``), поэтому он — только
        последний резерв. Метод НИКОГДА не поднимает исключений.
        """
        try:
            result = self._run_mixer(["list", "sink-inputs"])
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None:
            volume = parse_sink_input_volume(result.stdout or "", index)
            if volume is not None:
                return volume
        # Последний резерв: команда есть только в новых PA; на 12.2 не сработает.
        try:
            fallback = self._run_mixer(["get-sink-input-volume", str(index)])
        except (OSError, subprocess.SubprocessError):
            return None
        output = (fallback.stdout or "").strip()
        if not output or "No valid command specified" in output:
            return None
        match = _VOLUME_RE.search(output)
        return int(match.group(1)) if match else None

    def set_sink_input_volume(self, index: int, percent: int) -> None:
        """Устанавливает громкость sink-input в процентах (0..150)."""
        level = max(0, min(150, int(percent)))
        try:
            self._run_mixer(["set-sink-input-volume", str(index), f"{level}%"])
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Не удалось изменить громкость sink-input %s: %s", index, exc)

    def _ducked(self, restore: Optional[Callable[[int], None]] = None):
        """Контекстный менеджер: приглушает sink-input MPD и восстанавливает его."""
        return _DuckContext(self, restore)


class _DuckContext:
    """Приглушение ЗВУКА MPD (его sink-input) на время объявления.

    Глобальный sink НЕ трогаем: иначе тише становится и само объявление. Если
    sink-input MPD не найден (станция не играет) — ничего не делаем, без ошибок.
    Громкость читается через :meth:`TTS.get_sink_input_volume` (разбор ``pactl
    list sink-inputs`` с принудительной локалью ``C``; ``get-sink-input-volume``
    в PA 12.2 отсутствует). Дукинг включается ТОЛЬКО если исходную громкость
    удалось прочитать (иначе было бы нечего восстанавливать).
    """

    def __init__(self, tts: TTS, restore: Optional[Callable[[int], None]] = None) -> None:
        self._tts = tts
        self._restore = restore
        self._index: Optional[int] = None
        self._original: Optional[int] = None

    def __enter__(self) -> "_DuckContext":
        try:
            self._index = self._tts.find_sink_input()
        except Exception:  # noqa: BLE001 - доступ к PulseAudio не критичен
            self._index = None
        if self._index is None:
            return self
        self._original = self._tts.get_sink_input_volume(self._index)
        if self._original is not None:
            self._tts.set_sink_input_volume(self._index, self._tts.audio.duck_level)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._index is None or self._original is None:
            return
        if self._restore is not None:
            self._restore(self._original)
        else:
            self._tts.set_sink_input_volume(self._index, self._original)
