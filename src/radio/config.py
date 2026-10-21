"""Загрузка конфигурации радио.

Источники значений (в порядке возрастания приоритета):

1. значения по умолчанию (датaclasses ниже);
2. файл ``config.yaml`` (путь задаётся аргументом, ``RADIO_CONFIG`` или
   ``<корень проекта>/config.yaml``);
3. переменные окружения ``RADIO_*``.

Модуль не производит никаких действий во время импорта: конфиг читается
только по явному вызову :func:`load_config`.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

#: Корень проекта (``src/radio/config.py`` -> ``src/radio`` -> ``src`` -> корень).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CONFIG_NAME = "config.yaml"

log = logging.getLogger(__name__)

#: Трёхфазная кривая разгона громкости:
#: ``(длительность фазы, шаг, интервал)``. ``None`` в длительности — «до конца»
#: (допустим только в последней фазе).
RAMP_PHASES = ((3.0, 1, 0.40), (3.0, 3, 0.30), (None, 5, 0.25))
#: Максимальная длительность разгона громкости (сек) — страховка от залипания.
DEFAULT_RAMP_MAX_SECONDS = 30.0


@dataclass
class PathsConfig:
    """Пути к данным, музыке, кешу озвучки и legacy-файлам."""

    root: Path = PROJECT_ROOT
    data_dir: Path = PROJECT_ROOT / "data"
    music_dir: Path = PROJECT_ROOT / "library"
    voice_cache_dir: Path = PROJECT_ROOT / "data" / "voice_cache"
    sounds_dir: Path = PROJECT_ROOT / "data" / "sounds"
    #: Hand-editable каталог радиостанций (см. radio.stations.load).
    stations_file: Path = PROJECT_ROOT / "data" / "stations.txt"
    #: Отдельный каталог объявлений/праздников/дней рождения.
    schedule_dir: Path = PROJECT_ROOT / "data" / "schedule"
    #: Файлы по умолчанию выводятся из :attr:`schedule_dir` (см. :func:`_build_config`).
    holiday_file: Path = PROJECT_ROOT / "data" / "schedule" / "holidays.txt"
    birthday_file: Path = PROJECT_ROOT / "data" / "schedule" / "birthdays.txt"
    schedule_file: Path = PROJECT_ROOT / "data" / "schedule" / "schedule.txt"
    log_dir: Path = PROJECT_ROOT / "data" / "logs"

    def ensure_dirs(self) -> None:
        """Создаёт каталоги данных (идемпотентно)."""
        for path in (
            self.data_dir,
            self.music_dir,
            self.voice_cache_dir,
            self.sounds_dir,
            self.schedule_dir,
            self.log_dir,
        ):
            Path(path).mkdir(parents=True, exist_ok=True)


@dataclass
class MPDConfig:
    """Параметры подключения к MPD."""

    host: str = "localhost"
    port: int = 6600
    timeout: float = 10.0
    password: Optional[str] = None


@dataclass
class YoutubotConfig:
    """Доступ к серверу youtubot по SFTP и имена файлов контракта."""

    host: str = ""
    port: int = 22
    user: str = ""
    password: Optional[str] = None
    key_file: Optional[Path] = None
    host_key: Optional[str] = None
    channel_dir: str = "downloads/pi"
    known_filename: str = "known.txt"
    request_filename: str = "request.txt"
    playlist_filename: str = "playlist.txt"
    connect_timeout: float = 15.0
    operation_timeout: float = 60.0
    #: Устаревший синоним (используется только legacy ``YtFetcher.sync``).
    max_local_files: int = 3
    #: Размер локальной библиотеки «Моего плейлиста» (LRU-буфер), треков.
    buffer_size: int = 500
    #: Удалять проигранный трек с диска; False — оставляем в библиотеке, размер
    #: держит buffer_size (LRU-вытеснение).
    remove_played_files: bool = False
    #: Размер волны (контракт сервера: 1 сид + 5 = 6).
    wave_size: int = 6
    #: Сколько треков максимум забирать за один такт фоновой докачки (щадит MPD).
    sync_batch_size: int = 2
    #: Пауза между тактами фоновой докачки, сек.
    sync_batch_sleep: float = 0.5
    #: TTL флага «Загружаю волну…», сек (страховка от залипания спиннера).
    pending_seconds: float = 300.0
    #: Сколько ждать пункт волны, которого нет ни на сервере, ни локально, сек.
    wave_stall_seconds: float = 120.0
    delete_remote_after_download: bool = True


@dataclass
class WeatherConfig:
    """Open-Meteo: координаты и сетевые параметры."""

    latitude: Optional[float] = None
    longitude: Optional[float] = None
    timezone: str = "Europe/Moscow"
    timeout: float = 15.0
    retries: int = 3

    @property
    def configured(self) -> bool:
        """Заданы ли координаты (иначе запрос погоды невозможен)."""
        return self.latitude is not None and self.longitude is not None


@dataclass
class WebConfig:
    """Параметры Flask-сервера."""

    host: str = "0.0.0.0"
    port: int = 8083
    debug: bool = False


@dataclass
class AudioConfig:
    """PulseAudio: sink, громкость, ducking, проигрыватели."""

    sink: str = "@DEFAULT_SINK@"
    #: До какого процента приглушать ЗВУК MPD (его sink-input) под TTS/бип.
    #: По умолчанию 0 — станция полностью замолкает на время объявления.
    duck_level: int = 0
    #: ``application.name`` sink-input MPD в PulseAudio (кого приглушать).
    duck_input_name: str = "Music Player Daemon"
    volume_min: int = 0
    volume_max: int = 100
    volume_step: int = 5
    #: Плеер: ``auto`` (ffplay -> paplay -> aplay) либо явное имя/путь.
    player: str = "auto"
    #: Громкость для ffplay (``-volume`` 0..100); ``None`` — не задавать.
    player_volume: Optional[int] = None
    #: Движок сэмплов: ``ffmpeg`` (``ffmpeg | pacat``, по умолчанию) либо
    #: ``vlc`` (libvlc, реальный конец по событию).
    sample_player: str = "ffmpeg"
    #: Явная тишина после сэмпла в VLC-пути, мс (пад в ffmpeg-пути — play_pad_ms).
    sample_tail_ms: int = 250
    #: Громкость сэмплов расписания (звуковые образцы), 0..100.
    sample_volume: int = 40
    #: Буфер ``pacat`` для ffmpeg-пути сэмплов, мс (``--latency-msec``).
    #: 200 мс — как у текущего sink; ``0``/``None`` — не передавать параметр.
    sample_latency_ms: Optional[int] = 200
    #: Насколько громче ТЕКУЩЕЙ громкости MPD играть объявления (погода,
    #: праздники), в процентных пунктах. 10 = «текущая + 10%». Кап 0..100.
    announce_headroom: int = 10
    #: Жёсткий предел громкости объявлений (0..100). Даже при громкости MPD 100
    #: объявление не играет громче этого значения — бережёт уши ночью.
    announce_max: int = 60
    #: Сколько раз пробовать синтез ОДНОЙ фразы при обычных ошибках
    #: (таймаут, 429, 5xx), прежде чем считать фразу потерянной.
    speech_attempts: int = 5
    #: Сколько попыток для сетевых ошибок (DNS, отказ соединения, обрыв):
    #: Wi-Fi может вернуться, но ждать минутами нельзя.
    speech_network_attempts: int = 5
    #: Таймаут одной попытки синтеза фразы, сек.
    speech_timeout: float = 8.0
    #: Сигнал при отказе синтеза: файл в ``paths.sounds_dir`` (``None`` — без
    #: сигнала). По умолчанию — ``r2d2.mp3`` (тот же джингл, что на загрузке).
    error_sound: Optional[Path] = Path("r2d2.mp3")
    #: Предохранитель проигрывания, сек (для НЕИЗВЕСТНОЙ длительности; известная
    #: длительность не урезается — см. ``tts.playback_timeout``).
    play_timeout: float = 30.0
    #: Страховочный пад, мс: ГАРАНТИЯ против сброса буфера PulseAudio при
    #: закрытии потока (PA выбрасывает недоигранное до ~1.9 с). Пад — нижняя
    #: граница ожидания: досыпается даже после успешного дренажа sink-input.
    #: 1200 мс — компромисс «слышно целиком / не слишком долго».
    play_pad_ms: int = 1200
    #: Затухание в конце аудио, мс: короткий fade-out убирает щелчок на резком
    #: конце джингла/бипа. 0 — выключить. Отрицательные значения обнуляются.
    play_fade_ms: int = 40
    #: Тишина в начале потока, мс: PulseAudio должен успеть открыть sink-input
    #: до первых сэмплов, иначе начало фразы «съедается». 0 — выключить.
    start_delay_ms: int = 150
    #: Целевая громкость voiceHAT-sink (0..100): выставляется при загрузке, чтобы
    #: не было двойного затухания (PA-sink × MPD-software). По умолчанию 100:
    #: громкостью управляет MPD, а не sink (иначе затухание двойное).
    sink_volume: int = 100
    #: Громкость MPD при загрузке (0..100); ``None`` — не трогать сохранённую.
    boot_volume: Optional[int] = None
    mixer: str = "pactl"
    beep_file: Optional[Path] = None
    #: Путь к межпроцессному файлу-замку объявлений (radio-web ↔ radio-gpio).
    #: ``None`` — ``/run/radio/audio.lock`` с фолбэком ``data/audio.lock``;
    #: переменная окружения ``RADIO_AUDIO_LOCK`` переопределяет путь.
    lock_path: Optional[str] = None
    #: Сколько ждать освобождения чужого объявления, сек. Не дождались — текущее
    #: объявление/писк пропускается (вызывающие не должны зависать/падать).
    lock_timeout: float = 30.0


@dataclass
class NetConfig:
    """Сетевые вызовы (gTTS, SFTP): число попыток, backoff и таймаут."""

    attempts: int = 3
    backoff: float = 1.5
    timeout: float = 15.0


@dataclass
class GPIOConfig:
    """Параметры кнопки и светодиода."""

    enabled: bool = False
    button_pin: int = 23
    led_pin: int = 25
    #: Пин SDMODE аппаратного усилителя voiceHAT (включаем при тишине).
    amp_pin: int = 16
    hold_time: float = 0.7
    bounce_time: float = 0.05
    poweroff_hold: float = 30.0
    click_window: float = 0.7
    #: Фазы разгона ``(секунды|null, шаг, интервал)``; см. :data:`RAMP_PHASES`.
    ramp_phases: tuple = RAMP_PHASES
    #: Предел длительности разгона, сек.
    ramp_max_seconds: float = DEFAULT_RAMP_MAX_SECONDS
    #: Устарело: тон 882 Гц больше не используется (оставлено для совместимости).
    tone_enabled: bool = True
    #: Легаси-писк короткого нажатия (``gpio.beep_enabled``).
    beep_enabled: bool = True
    #: Удержание, на котором меняется источник, сек.
    source_hold_seconds: float = 2.0
    #: Удержание, на котором звучит предупреждение о выключении, сек.
    poweroff_warn_seconds: float = 20.0
    #: Шаг громкости для жестов 3/4 клика.
    volume_click_step: int = 5


@dataclass
class BootConfig:
    """Приветствие при загрузке устройства (джингл + озвучка адреса)."""

    enabled: bool = True
    jingle: str = "r2d2.mp3"
    #: Проигрывать короткий тестовый сигнал при проверке цепочки (boot.probe).
    probe: bool = True
    #: Проверять готовность звуковой цепочки на старте (boot.verify).
    verify: bool = True
    #: Молчать после загрузки: поставить флаг ``user_paused`` (не автовозбуждать).
    silent: bool = True
    #: Громкость приветствия (0..100); ``None`` — MPD-громкость + announce_headroom.
    volume: Optional[int] = None


@dataclass
class AutoplayConfig:
    """Живая очередь «Моего плейлиста» + автопродление «бесконечного радио»."""

    enabled: bool = True
    #: Целевой размер живой очереди MPD (буфер), треков.
    list_target: int = 3
    #: Период фонового такта (добор + автопродление), сек.
    poll_interval: float = 30.0
    #: Окно догона расписания объявлений, мин: событие играется, если опрос
    #: попал в ``[due, due + N]``. ``0`` — только точное совпадение ``HH:MM``.
    catch_up_minutes: int = 15
    #: Запросить новую пачку, когда в обменной папке осталось <= N незабранных аудио.
    server_refill_at: int = 1
    #: Заказ уходит ТОЛЬКО когда хвост исчерпан: от курсора не осталось ни
    #: одного пункта манифеста (включая нерезолвимые «обещания»). Строгое
    #: легаси-правило, буфер MPD не учитывается. Ручка оставлена для
    #: совместимости конфигурации; ``0`` = заказ по факту исчерпания хвоста.
    request_margin: int = 0
    #: Не чаще одного автозапроса за N секунд.
    cooldown_seconds: float = 180.0
    #: Не повторять один и тот же сид чаще, чем раз в N секунд.
    seed_cooldown_seconds: float = 1800.0
    #: Пауза после отправки запроса, пока сервер готовит пачку (сек).
    pending_seconds: float = 300.0
    #: Сколько ждать недоступный пункт волны, сек, затем пропустить.
    wave_stall_seconds: float = 120.0
    #: Сколько терпеть «молчащий» сервер (request.txt висит, файлы в канале
    #: не обновляются), сек, прежде чем счесть запрос протухшим и продолжить.
    request_stale_seconds: float = 1800.0
    #: Добирать буфер из локальной библиотеки, когда манифест и сервер ничего
    #: не дают.
    local_refill: bool = True
    #: Если локальная очередь пуста — играть станцию, чтобы не было тишины.
    fallback_enabled: bool = True
    #: id станции из ``stations.py`` для фолбэка.
    fallback_station: str = "europa-plus"


@dataclass
class Config:
    """Полная конфигурация приложения."""

    paths: PathsConfig = field(default_factory=PathsConfig)
    mpd: MPDConfig = field(default_factory=MPDConfig)
    youtubot: YoutubotConfig = field(default_factory=YoutubotConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    web: WebConfig = field(default_factory=WebConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    gpio: GPIOConfig = field(default_factory=GPIOConfig)
    boot: BootConfig = field(default_factory=BootConfig)
    autoplay: AutoplayConfig = field(default_factory=AutoplayConfig)
    net: NetConfig = field(default_factory=NetConfig)
    source_file: Optional[Path] = None


def _resolve_path(value: Any, base: Path) -> Path:
    """Разрешает путь относительно ``base``, если он не абсолютный."""
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def _as_bool(value: Any, default: bool = False) -> bool:
    """Приводит значение к bool (поддерживает строки yaml/env)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "да"}


def _as_optional_str(value: Any) -> Optional[str]:
    """Пустые строки и ``null`` превращает в ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_ramp_phases(value: Any) -> tuple:
    """Разбирает ``gpio.ramp_phases``; при мусоре возвращает дефолт.

    Формат элемента: ``[seconds|null, step, interval]``. Допускается list или
    tuple ровно из трёх чисел: ``step``/``interval`` > 0, длительность > 0 либо
    ``null`` (только в последней фазе).
    """
    if value is None:
        return RAMP_PHASES
    try:
        items = list(value)
    except TypeError:
        log.warning("config: gpio.ramp_phases — не список, беру дефолт")
        return RAMP_PHASES
    if not items:
        log.warning("config: gpio.ramp_phases пуст, беру дефолт")
        return RAMP_PHASES

    phases = []
    for index, item in enumerate(items):
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            log.warning(
                "config: gpio.ramp_phases[%d] должен быть "
                "[секунды|null, шаг, интервал] — беру дефолт",
                index,
            )
            return RAMP_PHASES
        raw_duration, raw_step, raw_interval = item
        if raw_duration is None:
            duration: Optional[float] = None
        else:
            try:
                duration = float(raw_duration)
            except (TypeError, ValueError):
                log.warning(
                    "config: gpio.ramp_phases[%d] — длительность не число, "
                    "беру дефолт",
                    index,
                )
                return RAMP_PHASES
            if duration <= 0:
                log.warning(
                    "config: gpio.ramp_phases[%d] — длительность должна быть "
                    "> 0 или null, беру дефолт",
                    index,
                )
                return RAMP_PHASES
        try:
            step = int(raw_step)
            interval = float(raw_interval)
        except (TypeError, ValueError):
            log.warning(
                "config: gpio.ramp_phases[%d] — шаг/интервал не числа, "
                "беру дефолт",
                index,
            )
            return RAMP_PHASES
        if step <= 0 or interval <= 0:
            log.warning(
                "config: gpio.ramp_phases[%d] — шаг и интервал должны быть > 0, "
                "беру дефолт",
                index,
            )
            return RAMP_PHASES
        phases.append((duration, step, interval))

    for index, (duration, _step, _interval) in enumerate(phases[:-1]):
        if duration is None:
            log.warning(
                "config: gpio.ramp_phases[%d] — null-длительность допустима "
                "только в последней фазе, беру дефолт",
                index,
            )
            return RAMP_PHASES
    return tuple(phases)


def _as_non_negative_float(value: Any, default: float) -> float:
    """Приводит значение к неотрицательному float; иначе warning и дефолт."""
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        log.warning(
            "config: ожидалось неотрицательное число, беру %.1f", default
        )
        return default
    if parsed < 0:
        log.warning(
            "config: значение должно быть >= 0, беру %.1f", default
        )
        return default
    return parsed


def _as_positive_float(value: Any, default: float) -> float:
    """Приводит значение к положительному float; иначе пишет warning и дефолт."""
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        log.warning(
            "config: ожидалось положительное число, беру %.1f", default
        )
        return default
    if parsed <= 0:
        log.warning(
            "config: значение должно быть > 0, беру %.1f", default
        )
        return default
    return parsed


def _build_config(data: Dict[str, Any], root: Path) -> Config:
    """Собирает :class:`Config` из словаря yaml (все секции опциональны)."""
    paths_data = data.get("paths") or {}
    cfg = Config()
    # Общий каталог объявлений; из него выводятся пути к трём файлам, если
    # конкретный файл не задан явно в yaml.
    schedule_dir = _resolve_path(
        paths_data.get("schedule_dir", "data/schedule"), root
    )
    paths = PathsConfig(
        root=root,
        data_dir=_resolve_path(paths_data.get("data_dir", "data"), root),
        music_dir=_resolve_path(paths_data.get("music_dir", "library"), root),
        voice_cache_dir=_resolve_path(
            paths_data.get("voice_cache_dir", "data/voice_cache"), root
        ),
        sounds_dir=_resolve_path(paths_data.get("sounds_dir", "data/sounds"), root),
        stations_file=_resolve_path(
            paths_data.get("stations_file", "data/stations.txt"), root
        ),
        schedule_dir=schedule_dir,
        holiday_file=_resolve_path(
            paths_data.get("holiday_file", schedule_dir / "holidays.txt"), root
        ),
        birthday_file=_resolve_path(
            paths_data.get("birthday_file", schedule_dir / "birthdays.txt"), root
        ),
        schedule_file=_resolve_path(
            paths_data.get("schedule_file", schedule_dir / "schedule.txt"), root
        ),
        log_dir=_resolve_path(paths_data.get("log_dir", "data/logs"), root),
    )
    cfg.paths = paths

    mpd_data = data.get("mpd") or {}
    cfg.mpd = MPDConfig(
        host=str(mpd_data.get("host", "localhost")),
        port=int(mpd_data.get("port", 6600)),
        timeout=float(mpd_data.get("timeout", 10.0)),
        password=_as_optional_str(mpd_data.get("password")),
    )

    yt_data = data.get("youtubot") or {}
    key_file = _as_optional_str(yt_data.get("key_file"))
    cfg.youtubot = YoutubotConfig(
        host=str(yt_data.get("host", "") or ""),
        port=int(yt_data.get("port", 22)),
        user=str(yt_data.get("user", "") or ""),
        password=_as_optional_str(yt_data.get("password")),
        key_file=_resolve_path(key_file, root) if key_file else None,
        host_key=_as_optional_str(yt_data.get("host_key")),
        channel_dir=str(yt_data.get("channel_dir", "downloads/pi")),
        known_filename=str(yt_data.get("known_filename", "known.txt")),
        request_filename=str(yt_data.get("request_filename", "request.txt")),
        playlist_filename=str(yt_data.get("playlist_filename", "playlist.txt")),
        connect_timeout=float(yt_data.get("connect_timeout", 15.0)),
        operation_timeout=float(yt_data.get("operation_timeout", 60.0)),
        max_local_files=int(yt_data.get("max_local_files", 3)),
        buffer_size=int(yt_data.get("buffer_size", 500)),
        remove_played_files=_as_bool(yt_data.get("remove_played_files"), False),
        wave_size=int(yt_data.get("wave_size", 6)),
        sync_batch_size=int(yt_data.get("sync_batch_size", 2)),
        sync_batch_sleep=float(yt_data.get("sync_batch_sleep", 0.5)),
        pending_seconds=float(yt_data.get("pending_seconds", 300.0)),
        wave_stall_seconds=float(yt_data.get("wave_stall_seconds", 120.0)),
        delete_remote_after_download=_as_bool(
            yt_data.get("delete_remote_after_download"), True
        ),
    )

    weather_data = data.get("weather") or {}
    cfg.weather = WeatherConfig(
        latitude=_to_float_or_none(weather_data.get("latitude")),
        longitude=_to_float_or_none(weather_data.get("longitude")),
        timezone=str(weather_data.get("timezone", "Europe/Moscow")),
        timeout=float(weather_data.get("timeout", 15.0)),
        retries=int(weather_data.get("retries", 3)),
    )

    web_data = data.get("web") or {}
    cfg.web = WebConfig(
        host=str(web_data.get("host", "0.0.0.0")),
        port=int(web_data.get("port", 8083)),
        debug=_as_bool(web_data.get("debug"), False),
    )

    audio_data = data.get("audio") or {}
    beep = _as_optional_str(audio_data.get("beep_file"))
    # Пустое/отсутствующее значение — дефолт ``r2d2.mp3`` (как в
    # config.example.yaml). Явный ``null``/"" отключает сигнал.
    error_sound = _as_optional_str(audio_data.get("error_sound", "r2d2.mp3"))
    cfg.audio = AudioConfig(
        sink=str(audio_data.get("sink", "@DEFAULT_SINK@")),
        duck_level=int(audio_data.get("duck_level", 0)),
        duck_input_name=str(
            audio_data.get("duck_input_name", "Music Player Daemon")
        ),
        volume_min=int(audio_data.get("volume_min", 0)),
        volume_max=int(audio_data.get("volume_max", 100)),
        volume_step=int(audio_data.get("volume_step", 5)),
        player=str(audio_data.get("player", "auto")),
        player_volume=_to_int_or_none(audio_data.get("player_volume")),
        sample_player=str(audio_data.get("sample_player", "ffmpeg")).strip().lower()
        or "ffmpeg",
        sample_tail_ms=max(0, int(audio_data.get("sample_tail_ms", 250))),
        sample_volume=max(0, min(100, int(audio_data.get("sample_volume", 40)))),
        sample_latency_ms=_to_non_negative_int_or_none(
            audio_data.get("sample_latency_ms", 200)
        ),
        announce_headroom=int(audio_data.get("announce_headroom", 10)),
        announce_max=max(0, min(100, int(audio_data.get("announce_max", 60)))),
        speech_attempts=max(1, int(audio_data.get("speech_attempts", 5))),
        speech_network_attempts=max(
            1, int(audio_data.get("speech_network_attempts", 5))
        ),
        speech_timeout=max(1.0, float(audio_data.get("speech_timeout", 8.0))),
        error_sound=(
            _resolve_path(error_sound, cfg.paths.sounds_dir)
            if error_sound
            else None
        ),
        play_timeout=float(audio_data.get("play_timeout", 30.0)),
        play_pad_ms=int(audio_data.get("play_pad_ms", 1200)),
        play_fade_ms=max(0, int(audio_data.get("play_fade_ms", 40))),
        start_delay_ms=max(0, int(audio_data.get("start_delay_ms", 150))),
        sink_volume=max(0, min(100, int(audio_data.get("sink_volume", 100)))),
        boot_volume=_to_int_or_none(audio_data.get("boot_volume")),
        mixer=str(audio_data.get("mixer", "pactl")),
        beep_file=_resolve_path(beep, root) if beep else None,
        lock_path=_as_optional_str(audio_data.get("lock_path")),
        lock_timeout=_as_non_negative_float(
            audio_data.get("lock_timeout"), 30.0
        ),
    )

    gpio_data = data.get("gpio") or {}
    cfg.gpio = GPIOConfig(
        enabled=_as_bool(gpio_data.get("enabled"), False),
        button_pin=int(gpio_data.get("button_pin", 23)),
        led_pin=int(gpio_data.get("led_pin", 25)),
        amp_pin=int(gpio_data.get("amp_pin", 16) or 16),
        hold_time=float(gpio_data.get("hold_time", 0.7)),
        bounce_time=float(gpio_data.get("bounce_time", 0.05)),
        poweroff_hold=float(gpio_data.get("poweroff_hold", 30.0)),
        click_window=float(gpio_data.get("click_window", 0.7)),
        ramp_phases=_parse_ramp_phases(gpio_data.get("ramp_phases")),
        ramp_max_seconds=_as_positive_float(
            gpio_data.get("ramp_max_seconds"), DEFAULT_RAMP_MAX_SECONDS
        ),
        tone_enabled=_as_bool(gpio_data.get("tone_enabled"), True),
        beep_enabled=_as_bool(gpio_data.get("beep_enabled"), True),
        source_hold_seconds=float(gpio_data.get("source_hold_seconds", 2.0)),
        poweroff_warn_seconds=float(
            gpio_data.get("poweroff_warn_seconds", 20.0)
        ),
        volume_click_step=int(gpio_data.get("volume_click_step", 5)),
    )

    boot_data = data.get("boot") or {}
    cfg.boot = BootConfig(
        enabled=_as_bool(boot_data.get("enabled"), True),
        jingle=str(boot_data.get("jingle", "r2d2.mp3")),
        probe=_as_bool(boot_data.get("probe"), True),
        verify=_as_bool(boot_data.get("verify"), True),
        silent=_as_bool(boot_data.get("silent"), True),
        volume=_to_int_or_none(boot_data.get("volume")),
    )

    autoplay_data = data.get("autoplay") or {}
    cfg.autoplay = AutoplayConfig(
        enabled=_as_bool(autoplay_data.get("enabled"), True),
        list_target=int(autoplay_data.get("list_target", 3)),
        poll_interval=float(autoplay_data.get("poll_interval", 30.0)),
        catch_up_minutes=max(
            0, min(180, int(autoplay_data.get("catch_up_minutes", 15)))
        ),
        server_refill_at=int(autoplay_data.get("server_refill_at", 1)),
        request_margin=int(autoplay_data.get("request_margin", 0)),
        cooldown_seconds=float(autoplay_data.get("cooldown_seconds", 180.0)),
        seed_cooldown_seconds=float(
            autoplay_data.get("seed_cooldown_seconds", 1800.0)
        ),
        pending_seconds=float(autoplay_data.get("pending_seconds", 300.0)),
        wave_stall_seconds=float(autoplay_data.get("wave_stall_seconds", 120.0)),
        request_stale_seconds=float(autoplay_data.get("request_stale_seconds", 1800.0)),
        local_refill=_as_bool(autoplay_data.get("local_refill"), True),
        fallback_enabled=_as_bool(autoplay_data.get("fallback_enabled"), True),
        fallback_station=str(autoplay_data.get("fallback_station", "europa-plus")),
    )

    net_data = data.get("net") or {}
    cfg.net = NetConfig(
        attempts=int(net_data.get("attempts", 3)),
        backoff=float(net_data.get("backoff", 1.5)),
        timeout=float(net_data.get("timeout", 15.0)),
    )
    return cfg


def _to_float_or_none(value: Any) -> Optional[float]:
    """Преобразует значение в float; ``None``/пусто -> ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return float(text)


def _to_int_or_none(value: Any) -> Optional[int]:
    """Преобразует значение в int; ``None``/пусто -> ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return int(float(text))


def _to_non_negative_int_or_none(value: Any) -> Optional[int]:
    """Как :func:`_to_int_or_none`, но отрицательные значения → ``0``.

    Нужен для ``audio.sample_latency_ms``: ``None``/пусто → ``None``
    (не передавать ``--latency-msec``), отрицательное → ``0``.
    """
    parsed = _to_int_or_none(value)
    if parsed is None:
        return None
    return max(0, parsed)


def _apply_env(cfg: Config, paths_data: Optional[Dict[str, Any]] = None) -> None:
    """Накатывает переопределения из переменных окружения ``RADIO_*``.

    :param paths_data: секция ``paths`` из yaml. Нужна, чтобы понять, какие из
        трёх файлов расписания заданы явно и потому не должны переопределяться
        переменной ``RADIO_SCHEDULE_DIR``.
    """
    paths_data = paths_data or {}

    def get(name: str) -> str:
        """Возвращает значение переменной окружения или пустую строку."""
        return os.environ.get(name) or ""

    def _env_path(name: str) -> Optional[Path]:
        raw = get(name)
        if raw.strip() == "":
            return None
        return _resolve_path(raw, cfg.paths.root)

    # Пути
    for env_name, attr in (
        ("RADIO_DATA_DIR", "data_dir"),
        ("RADIO_MUSIC_DIR", "music_dir"),
        ("RADIO_VOICE_CACHE_DIR", "voice_cache_dir"),
        ("RADIO_SOUNDS_DIR", "sounds_dir"),
        ("RADIO_STATIONS_FILE", "stations_file"),
        ("RADIO_SCHEDULE_DIR", "schedule_dir"),
        ("RADIO_HOLIDAY_FILE", "holiday_file"),
        ("RADIO_BIRTHDAY_FILE", "birthday_file"),
        ("RADIO_SCHEDULE_FILE", "schedule_file"),
        ("RADIO_LOG_DIR", "log_dir"),
    ):
        value = _env_path(env_name)
        if value is not None:
            setattr(cfg.paths, attr, value)

    # Если каталог расписания переопределён переменной окружения, то файлы,
    # НЕ заданные явно (ни в yaml, ни своей переменной), следуют за ним.
    env_schedule_dir = _env_path("RADIO_SCHEDULE_DIR")
    if env_schedule_dir is not None:
        for env_name, attr, filename in (
            ("RADIO_HOLIDAY_FILE", "holiday_file", "holidays.txt"),
            ("RADIO_BIRTHDAY_FILE", "birthday_file", "birthdays.txt"),
            ("RADIO_SCHEDULE_FILE", "schedule_file", "schedule.txt"),
        ):
            if paths_data.get(attr) is not None:
                continue
            if get(env_name).strip():
                continue
            setattr(cfg.paths, attr, env_schedule_dir / filename)

    # MPD
    if get("RADIO_MPD_HOST"):
        cfg.mpd.host = get("RADIO_MPD_HOST")
    if get("RADIO_MPD_PORT"):
        cfg.mpd.port = int(get("RADIO_MPD_PORT"))
    if get("RADIO_MPD_PASSWORD"):
        cfg.mpd.password = get("RADIO_MPD_PASSWORD")

    # youtubot
    if get("RADIO_YOUTUBOT_HOST"):
        cfg.youtubot.host = get("RADIO_YOUTUBOT_HOST")
    if get("RADIO_YOUTUBOT_PORT"):
        cfg.youtubot.port = int(get("RADIO_YOUTUBOT_PORT"))
    if get("RADIO_YOUTUBOT_USER"):
        cfg.youtubot.user = get("RADIO_YOUTUBOT_USER")
    if get("RADIO_YOUTUBOT_PASSWORD"):
        cfg.youtubot.password = get("RADIO_YOUTUBOT_PASSWORD")
    key_env = _env_path("RADIO_YOUTUBOT_KEY_FILE")
    if key_env is not None:
        cfg.youtubot.key_file = key_env
    if get("RADIO_YOUTUBOT_CHANNEL_DIR"):
        cfg.youtubot.channel_dir = get("RADIO_YOUTUBOT_CHANNEL_DIR")
    if get("RADIO_YOUTUBOT_BUFFER_SIZE"):
        cfg.youtubot.buffer_size = int(get("RADIO_YOUTUBOT_BUFFER_SIZE"))
    if get("RADIO_YOUTUBOT_REMOVE_PLAYED_FILES"):
        cfg.youtubot.remove_played_files = _as_bool(
            get("RADIO_YOUTUBOT_REMOVE_PLAYED_FILES"),
            cfg.youtubot.remove_played_files,
        )
    if get("RADIO_YOUTUBOT_WAVE_SIZE"):
        cfg.youtubot.wave_size = int(get("RADIO_YOUTUBOT_WAVE_SIZE"))
    if get("RADIO_YOUTUBOT_SYNC_BATCH_SIZE"):
        cfg.youtubot.sync_batch_size = int(get("RADIO_YOUTUBOT_SYNC_BATCH_SIZE"))

    # Погода
    if get("RADIO_WEATHER_LATITUDE"):
        cfg.weather.latitude = float(get("RADIO_WEATHER_LATITUDE"))
    if get("RADIO_WEATHER_LONGITUDE"):
        cfg.weather.longitude = float(get("RADIO_WEATHER_LONGITUDE"))
    if get("RADIO_WEATHER_TIMEZONE"):
        cfg.weather.timezone = get("RADIO_WEATHER_TIMEZONE")

    # Веб
    if get("RADIO_WEB_HOST"):
        cfg.web.host = get("RADIO_WEB_HOST")
    if get("RADIO_WEB_PORT"):
        cfg.web.port = int(get("RADIO_WEB_PORT"))

    # Аудио
    if get("RADIO_AUDIO_SINK"):
        cfg.audio.sink = get("RADIO_AUDIO_SINK")
    if get("RADIO_AUDIO_DUCK_LEVEL"):
        cfg.audio.duck_level = int(get("RADIO_AUDIO_DUCK_LEVEL"))
    if get("RADIO_AUDIO_DUCK_INPUT_NAME"):
        cfg.audio.duck_input_name = get("RADIO_AUDIO_DUCK_INPUT_NAME")
    if get("RADIO_AUDIO_VOLUME_STEP"):
        cfg.audio.volume_step = int(get("RADIO_AUDIO_VOLUME_STEP"))
    if get("RADIO_AUDIO_PLAYER"):
        cfg.audio.player = get("RADIO_AUDIO_PLAYER")
    if get("RADIO_AUDIO_PLAYER_VOLUME"):
        cfg.audio.player_volume = int(get("RADIO_AUDIO_PLAYER_VOLUME"))
    if get("RADIO_AUDIO_SAMPLE_PLAYER"):
        cfg.audio.sample_player = get("RADIO_AUDIO_SAMPLE_PLAYER").strip().lower()
    if get("RADIO_AUDIO_SAMPLE_TAIL_MS"):
        cfg.audio.sample_tail_ms = max(
            0, int(get("RADIO_AUDIO_SAMPLE_TAIL_MS"))
        )
    if get("RADIO_AUDIO_SAMPLE_VOLUME"):
        cfg.audio.sample_volume = max(
            0, min(100, int(get("RADIO_AUDIO_SAMPLE_VOLUME")))
        )
    if get("RADIO_AUDIO_SAMPLE_LATENCY_MS"):
        cfg.audio.sample_latency_ms = max(
            0, int(get("RADIO_AUDIO_SAMPLE_LATENCY_MS"))
        )
    if get("RADIO_AUDIO_ANNOUNCE_HEADROOM"):
        cfg.audio.announce_headroom = int(get("RADIO_AUDIO_ANNOUNCE_HEADROOM"))
    if get("RADIO_AUDIO_PLAY_TIMEOUT"):
        cfg.audio.play_timeout = float(get("RADIO_AUDIO_PLAY_TIMEOUT"))
    if get("RADIO_AUDIO_PLAY_PAD_MS"):
        cfg.audio.play_pad_ms = int(get("RADIO_AUDIO_PLAY_PAD_MS"))
    if get("RADIO_AUDIO_PLAY_FADE_MS"):
        cfg.audio.play_fade_ms = max(0, int(get("RADIO_AUDIO_PLAY_FADE_MS")))
    if get("RADIO_AUDIO_START_DELAY_MS"):
        cfg.audio.start_delay_ms = max(0, int(get("RADIO_AUDIO_START_DELAY_MS")))
    if get("RADIO_AUDIO_SINK_VOLUME"):
        cfg.audio.sink_volume = max(
            0, min(100, int(get("RADIO_AUDIO_SINK_VOLUME")))
        )
    if get("RADIO_AUDIO_BOOT_VOLUME"):
        cfg.audio.boot_volume = int(get("RADIO_AUDIO_BOOT_VOLUME"))

    # GPIO: пин усилителя voiceHAT, тон при удержании на паузе
    if get("RADIO_GPIO_AMP_PIN"):
        cfg.gpio.amp_pin = int(get("RADIO_GPIO_AMP_PIN"))
    if get("RADIO_GPIO_TONE"):
        cfg.gpio.tone_enabled = _as_bool(
            get("RADIO_GPIO_TONE"), cfg.gpio.tone_enabled
        )
    if get("RADIO_GPIO_BEEP"):
        cfg.gpio.beep_enabled = _as_bool(
            get("RADIO_GPIO_BEEP"), cfg.gpio.beep_enabled
        )
    if get("RADIO_GPIO_SOURCE_HOLD"):
        cfg.gpio.source_hold_seconds = float(get("RADIO_GPIO_SOURCE_HOLD"))
    if get("RADIO_GPIO_POWEROFF_WARN"):
        cfg.gpio.poweroff_warn_seconds = float(get("RADIO_GPIO_POWEROFF_WARN"))
    if get("RADIO_GPIO_VOLUME_STEP"):
        cfg.gpio.volume_click_step = int(get("RADIO_GPIO_VOLUME_STEP"))

    # Приветствие при загрузке
    if get("RADIO_BOOT_ENABLED"):
        cfg.boot.enabled = _as_bool(get("RADIO_BOOT_ENABLED"), cfg.boot.enabled)
    if get("RADIO_BOOT_JINGLE"):
        cfg.boot.jingle = get("RADIO_BOOT_JINGLE")
    if get("RADIO_BOOT_PROBE"):
        cfg.boot.probe = _as_bool(get("RADIO_BOOT_PROBE"), cfg.boot.probe)
    if get("RADIO_BOOT_VERIFY"):
        cfg.boot.verify = _as_bool(get("RADIO_BOOT_VERIFY"), cfg.boot.verify)
    if get("RADIO_BOOT_SILENT"):
        cfg.boot.silent = _as_bool(get("RADIO_BOOT_SILENT"), cfg.boot.silent)
    if get("RADIO_BOOT_VOLUME"):
        cfg.boot.volume = int(get("RADIO_BOOT_VOLUME"))

    # Топ-ап живой очереди «Моего плейлиста» / автопродление
    if get("RADIO_AUTOPLAY_ENABLED"):
        cfg.autoplay.enabled = _as_bool(get("RADIO_AUTOPLAY_ENABLED"), cfg.autoplay.enabled)
    if get("RADIO_AUTOPLAY_LIST_TARGET"):
        cfg.autoplay.list_target = int(get("RADIO_AUTOPLAY_LIST_TARGET"))
    if get("RADIO_AUTOPLAY_POLL_INTERVAL"):
        cfg.autoplay.poll_interval = float(get("RADIO_AUTOPLAY_POLL_INTERVAL"))
    if get("RADIO_AUTOPLAY_CATCH_UP_MINUTES"):
        cfg.autoplay.catch_up_minutes = max(
            0, min(180, int(get("RADIO_AUTOPLAY_CATCH_UP_MINUTES")))
        )
    if get("RADIO_AUTOPLAY_SERVER_REFILL_AT"):
        cfg.autoplay.server_refill_at = int(get("RADIO_AUTOPLAY_SERVER_REFILL_AT"))
    if get("RADIO_AUTOPLAY_REQUEST_MARGIN"):
        cfg.autoplay.request_margin = int(get("RADIO_AUTOPLAY_REQUEST_MARGIN"))
    if get("RADIO_AUTOPLAY_COOLDOWN_SECONDS"):
        cfg.autoplay.cooldown_seconds = float(get("RADIO_AUTOPLAY_COOLDOWN_SECONDS"))
    if get("RADIO_AUTOPLAY_SEED_COOLDOWN_SECONDS"):
        cfg.autoplay.seed_cooldown_seconds = float(
            get("RADIO_AUTOPLAY_SEED_COOLDOWN_SECONDS")
        )
    if get("RADIO_AUTOPLAY_PENDING_SECONDS"):
        cfg.autoplay.pending_seconds = float(get("RADIO_AUTOPLAY_PENDING_SECONDS"))
    if get("RADIO_AUTOPLAY_WAVE_STALL_SECONDS"):
        cfg.autoplay.wave_stall_seconds = float(get("RADIO_AUTOPLAY_WAVE_STALL_SECONDS"))
    if get("RADIO_AUTOPLAY_REQUEST_STALE_SECONDS"):
        cfg.autoplay.request_stale_seconds = float(
            get("RADIO_AUTOPLAY_REQUEST_STALE_SECONDS")
        )
    if get("RADIO_AUTOPLAY_LOCAL_REFILL"):
        cfg.autoplay.local_refill = _as_bool(
            get("RADIO_AUTOPLAY_LOCAL_REFILL"), cfg.autoplay.local_refill
        )
    if get("RADIO_AUTOPLAY_FALLBACK_ENABLED"):
        cfg.autoplay.fallback_enabled = _as_bool(
            get("RADIO_AUTOPLAY_FALLBACK_ENABLED"), cfg.autoplay.fallback_enabled
        )
    if get("RADIO_AUTOPLAY_FALLBACK_STATION"):
        cfg.autoplay.fallback_station = get("RADIO_AUTOPLAY_FALLBACK_STATION")

    # Сеть (повторы/таймауты внешних вызовов)
    if get("RADIO_NET_ATTEMPTS"):
        cfg.net.attempts = int(get("RADIO_NET_ATTEMPTS"))
    if get("RADIO_NET_BACKOFF"):
        cfg.net.backoff = float(get("RADIO_NET_BACKOFF"))
    if get("RADIO_NET_TIMEOUT"):
        cfg.net.timeout = float(get("RADIO_NET_TIMEOUT"))


def load_config(config_path: Optional[Any] = None) -> Config:
    """Загружает конфигурацию из yaml-файла и переменных окружения.

    :param config_path: явный путь к ``config.yaml``; если не задан, берётся
        из ``RADIO_CONFIG`` либо ``<корень проекта>/config.yaml``.
    :returns: заполненный :class:`Config`.
    """
    root = PROJECT_ROOT
    if config_path is None:
        config_path = os.environ.get("RADIO_CONFIG") or (root / DEFAULT_CONFIG_NAME)
    path = Path(config_path)

    data: Dict[str, Any] = {}
    if path.is_file():
        # PyYAML импортируется лениво: модуль остаётся импортируемым без него,
        # если конфигурационный файл не используется.
        import yaml

        with path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
        if not isinstance(loaded, dict):
            raise ValueError("config.yaml должен содержать словарь верхнего уровня")
        data = loaded

    cfg = _build_config(data, root)
    cfg.source_file = path if path.is_file() else None
    _apply_env(cfg, data.get("paths") or {})
    return cfg
