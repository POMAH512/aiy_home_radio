"""Озвучка через gTTS с кешем по sha256 и ducking'ом через PulseAudio.

Текст синтезируется онлайн (gTTS) и сохраняется в кеш как
``<sha256(text)>.mp3``. Синтез выполняется с повторами и ограничением времени
(см. :mod:`radio.netutil`).

Воспроизведение файлов (озвучка, джинглы, бипы) идёт через единый robust-плеер:
по умолчанию ``ffmpeg``, который отдаёт сырой PCM в ``pacat`` (нативный клиент
libpulse дренит буфер при EOF — хвост не обрезается и нет провалов на
voiceHAT), затем ``ffplay``, затем ``paplay``, затем ``aplay``. Каждый
запуск ограничен таймаутом, поэтому проигрывание не может «зависнуть». Целое
объявление (:meth:`TTS.speak`) при наличии ``ffmpeg`` идёт ОДНИМ потоком
``pacat`` (:meth:`TTS.stream_file`): отдельный процесс на фразу добавлял к её
стыку латентность вывода ~200 мс. На время
объявления приглушается sink-ВХОД MPD (его ``application.name``) через
``pactl set-sink-input-volume`` и восстанавливается после; глобальный sink не
трогаем (иначе тише становится и само объявление). gTTS импортируется лениво.
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from . import netutil
from .audio.ducking import SharedDuck
from .audio.duration import DurationCache
from .audio.errors import TTSError
from .audio.mixer import PulseMixer
from .audio.pacat import (
    _FFPROBE_TIMEOUT,
    _PCM_CHANNELS,
    _PCM_FORMAT,
    _PCM_RATE,
    _PLAY_FADE_MS,
    _PLAY_PAD_MS,
    _PLAY_TIMEOUT_CAP,
    _PLAY_TIMEOUT_MARGIN,
    _PLAY_TIMEOUT_MIN,
    _PLAYER_CANDIDATES,
    _PULSE_PLAYERS,
    _REVERSE_FADE_MAX_S,
    _ffprobe_duration,
    _play_fade_seconds,
    _play_pad_seconds,
    _playback_limit,
    _pulse_device,
    build_pacat_command,
    build_play_command,
    build_sample_pipeline,
    kill_pipeline_process,
    process_stderr,
    resolve_player,
    run_pipeline,
    wait_pipeline_process,
)
from .audio.pulse import (
    c_locale_env,
    parse_sink_input_index,  # noqa: F401 - реэкспорт для radio.init/тестов
    parse_sink_input_volume,  # noqa: F401 - реэкспорт для тестов
)
from .audio.sequence import DEFAULT_GAP_MS, run_sequence
from .audio.stream import PcmWriter
from .config import AudioConfig, NetConfig
from .text_split import split_sentences
from .tone import parse_sink_input
from .vlc_player import VlcSamplePlayer

log = logging.getLogger(__name__)

#: Допустимые символы для «произносимого» текста (защита от мусора).
_SAFE_TEXT_RE = re.compile(r"\s+")

#: Как часто опрашивать исчезновение sink-input при дренаже PA, сек.
_DRAIN_POLL = 0.05
#: Верхний предел ожидания дренажа PA, сек.
_DRAIN_MAX = 3.0

#: Размер блока при перекачке PCM из ffmpeg в единый поток pacat, байт.
_STREAM_CHUNK = 64 * 1024

#: Верхняя граница кешируемой фразы (в символах). Всё, что длиннее, синтезируется
#: во временный файл и удаляется после проигрывания.
CACHE_MAX_LEN = 500

#: Потолок числа файлов в кеше: держим самые новые по mtime.
CACHE_MAX_FILES = 500

#: Как часто (сек) подрезать кеш после записи новой фразы.
CACHE_TRIM_INTERVAL = 300.0

#: Запас к длительности фразы при чтении PCM из ffmpeg в единый поток, сек.
#: Больше длительности файла чтение идти не должно: декодирование быстрее
#: реального времени, а зависший ffmpeg иначе держал бы объявление вечно.
STREAM_READ_MARGIN = 2.0

#: Минимальный лимит чтения одной фразы (для очень коротких фраз), сек.
STREAM_MIN_TIMEOUT = 2.0

#: Как долго ждать завершения ffmpeg после EOF/убийства, сек.
STREAM_EXIT_TIMEOUT = 2.0

#: Устаревшее имя порога: раньше кешировались только короткие фразы.
SHORT_PHRASE_MAX_LEN = 40

#: База задержки между попытками для СЕТЕВОГО сбоя: обрыв Wi-Fi лечится дольше,
#: чем 429/5xx. 1.5 с даёт паузы 1.5/2.25/3.4/5.1 — около 12 с на пять попыток.
SPEECH_NETWORK_BACKOFF = 1.5


def should_cache(text: str) -> bool:
    """Кешировать ли фразу: да для любой непустой не длиннее :data:`CACHE_MAX_LEN`.

    Длина считается по уже нормализованному тексту (как в :meth:`TTS.synthesize`).
    """
    return 0 < len(text) <= CACHE_MAX_LEN


def _c_locale_env() -> dict:
    """Копия ``os.environ`` с локалью, принудительно выставленной в ``C``.

    Pi наследует ``LC_ALL=ru_RU.UTF-8``/``LANG=ru_RU.UTF-8``; из-за этого ``pactl``
    печатает ЛОКАЛИЗОВАННЫЕ ключи (``Поток данных #16`` вместо ``Sink Input #16``)
    и ломает англо-ключевые парсеры. Значение ПРИСВАИВАЕМ (не ``setdefault``):
    переменные уже есть в окружении — ``setdefault`` не помогал. См. тот же
    приём в ``init._default_run``.
    """
    return c_locale_env()


def text_hash(text: str, lang: str = "ru") -> str:
    """sha256-хеш текста (с языком), используется как имя файла кеша."""
    digest = hashlib.sha256(f"{lang}:{text}".encode("utf-8")).hexdigest()
    return digest


def cache_filename(text: str, lang: str = "ru") -> str:
    """Имя файла кеша для текста."""
    return f"{text_hash(text, lang)}.mp3"


#: Единый кэш длительностей: ``ffprobe`` зовётся только для нового/изменённого
#: файла. ``lambda`` резолвит модульную функцию в момент вызова — так тесты,
#: патчащие ``radio.tts._ffprobe_duration``, по-прежнему работают.
_DURATION_CACHE = DurationCache(lambda path: _ffprobe_duration(path))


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
    return _playback_limit(_DURATION_CACHE.duration(path), cap, pad_ms)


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
        #: Единый пульт PulseAudio (все вызовы pactl — через ``run``).
        #: Лямбда, а не связанный метод: monkeypatch ``_run_mixer`` продолжает
        #: работать и после создания порта.
        self._mixer_port = PulseMixer(
            lambda args, timeout=5.0: self._run_mixer(args, timeout),
            getattr(self.audio, "duck_input_name", "") or "",
        )
        #: Общий владелец рефкаунта ducking (вложенные объявления/бипы).
        self._duck = SharedDuck(
            self._mixer_port, int(self.audio.duck_level)
        )
        #: Временные файлы длинных (некешируемых) фраз: удаляются после проигрывания.
        self._transient: Set[Path] = set()
        #: Per-key замки синтеза: два потока не пишут один и тот же файл кеша.
        #: Слабые ссылки: замок живёт, пока его держит вызывающий поток, и не
        #: копит запись на каждый когда-либо озвученный текст.
        self._synth_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = (
            weakref.WeakValueDictionary()
        )
        self._synth_locks_guard = threading.Lock()
        #: Активные ``*.part`` (уникальные на попытку): trim_cache их не трогает.
        self._active_parts: Set[Path] = set()
        self._parts_guard = threading.Lock()
        #: Диагностика последнего синтеза: ``(секунды, кеш?, текст)``.
        self._last_synth: Optional[tuple] = None
        #: Момент последней подрезки кеша (monotonic): не чаще раза в 5 минут.
        self._last_cache_trim = 0.0
        #: libvlc-плеер сэмплов: только при ``audio.sample_player == "vlc"`` и
        #: доступном libvlc. ``None`` → прежний ffmpeg-путь (дренаж PA + пад).
        self._vlc: Optional[VlcSamplePlayer] = self._make_vlc_player()

    def _make_vlc_player(self) -> Optional[VlcSamplePlayer]:
        """Создаёт VLC-плеер, если он выбран в конфиге и реально доступен."""
        choice = str(getattr(self.audio, "sample_player", "ffmpeg") or "").strip().lower()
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

    def _key_lock(self, key: str) -> threading.Lock:
        """Замок на один текст кеша (под общим замком словаря)."""
        with self._synth_locks_guard:
            lock = self._synth_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._synth_locks[key] = lock
            return lock

    def _register_part(self, path: Path) -> None:
        """Помечает ``*.part`` активным: ``trim_cache`` его не удалит."""
        with self._parts_guard:
            self._active_parts.add(path)

    def _drop_part(self, path: Path) -> None:
        """Снимает пометку и удаляет незавершённую попытку (если осталась)."""
        with self._parts_guard:
            self._active_parts.discard(path)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001 - уборка не критична
            log.debug("TTS: не удалось удалить %s: %s", path, exc)

    def synthesize(self, text: str, lang: str = "ru") -> Path:
        """Синтезирует текст в mp3 и возвращает путь к файлу.

        Непустые фразы до :data:`CACHE_MAX_LEN` символов кладутся в библиотеку
        сэмплов (``cache_dir``) под детерминированным именем
        ``<sha256(text)>.mp3``; при следующем запросе они берутся из неё БЕЗ
        обращения к gTTS (быстрая проверка существования файла). Более длинные
        фразы синтезируются каждый раз во временный файл, который удаляется
        после проигрывания (см. :meth:`play_file`).

        Запись атомарна: каждая попытка пишет в УНИКАЛЬНЫЙ ``.part`` в каталоге
        кеша, а готовый файл публикуется через :func:`os.replace` только после
        успеха. Поэтому оборванная/таймаутная попытка не может затереть готовый
        кеш: брошенная нить пишет в свой временный файл, который подчищает
        :meth:`trim_cache`. Для одного текста берётся per-key ``Lock`` — два
        потока не синтезируют его одновременно.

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
        if not should_cache(text):
            return self._synthesize_transient(text, lang, started)

        # Два потока на один текст: второй ждёт первый и берёт готовый кеш.
        with self._key_lock(cached.name):
            if cached.is_file() and cached.stat().st_size > 0:
                self._remember_synthesis(started, True, text)
                return cached

            attempts, attempts_for, timeout, backoff_for = self._speech_retry_policy()
            created: List[Path] = []

            def attempt() -> Path:
                """Одна попытка в СВОЙ временный файл (не в целевой кеш)."""
                handle, name = tempfile.mkstemp(
                    prefix=f".{cached.stem}.",
                    suffix=".mp3.part",
                    dir=str(self.cache_dir),
                )
                os.close(handle)
                part = Path(name)
                created.append(part)
                self._register_part(part)
                try:
                    self._synthesize_attempt(text, lang, part)
                    if part.stat().st_size <= 0:
                        raise TTSError("Синтез вернул пустой файл")
                except BaseException:
                    self._drop_part(part)
                    raise
                return part

            try:
                produced = netutil.retry(
                    attempt,
                    attempts=attempts,
                    attempts_for=attempts_for,
                    backoff=self.net.backoff,
                    backoff_for=backoff_for,
                    timeout=timeout,
                    description="синтез gTTS",
                )
            except netutil.RetryError as exc:
                # Брошенная по таймауту нить могла ещё держать свой ``.part`` —
                # снимаем все временные файлы этой серии.
                for part in created:
                    self._drop_part(part)
                raise TTSError(
                    f"Не удалось синтезировать озвучку за "
                    f"{getattr(exc, 'attempts', attempts) or attempts} попыток"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - прочие сбои синтеза
                for part in created:
                    self._drop_part(part)
                raise TTSError(f"Не удалось синтезировать озвучку: {exc}") from exc

            try:
                if produced.stat().st_size <= 0:
                    raise TTSError("Синтез вернул пустой файл")
                # Публикация атомарна: читатель видит либо старый, либо целый
                # новый файл, но не полузаписанный.
                os.replace(str(produced), str(cached))
            except OSError as exc:
                self._drop_part(produced)
                raise TTSError("Синтез не создал файл озвучки") from exc
            finally:
                self._drop_part(produced)

        self._remember_synthesis(started, False, text)
        self._maybe_trim_cache()
        return cached

    def _synthesize_transient(self, text: str, lang: str, started: float) -> Path:
        """Синтез длинной (некешируемой) фразы во временный файл."""
        handle, name = tempfile.mkstemp(prefix="tts_", suffix=".mp3")
        os.close(handle)
        tmp_path = Path(name)
        attempts, attempts_for, timeout, backoff_for = self._speech_retry_policy()
        try:
            netutil.retry(
                lambda: self._synthesize_attempt(text, lang, tmp_path),
                attempts=attempts,
                attempts_for=attempts_for,
                backoff=self.net.backoff,
                backoff_for=backoff_for,
                timeout=timeout,
                description="синтез gTTS",
            )
        except netutil.RetryError as exc:
            tmp_path.unlink(missing_ok=True)
            raise TTSError(
                f"Не удалось синтезировать озвучку за "
                f"{getattr(exc, 'attempts', attempts) or attempts} попыток"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - прочие сбои синтеза
            tmp_path.unlink(missing_ok=True)
            raise TTSError(f"Не удалось синтезировать озвучку: {exc}") from exc

        try:
            if tmp_path.stat().st_size <= 0:
                raise TTSError("Синтез вернул пустой файл")
        except OSError as exc:
            raise TTSError("Синтез не создал файл озвучки") from exc

        self._transient.add(tmp_path)
        self._remember_synthesis(started, False, text)
        return tmp_path

    def _remember_synthesis(
        self, started: float, cache_hit: bool, text: str
    ) -> None:
        """Запоминает длительность синтеза для сводного DEBUG-лога в play_file."""
        self._last_synth = (time.monotonic() - started, cache_hit, text)

    def trim_cache(
        self, cap: int = CACHE_MAX_FILES, *, now: Optional[float] = None
    ) -> int:
        """Подрезает кеш: оставляет ``cap`` самых новых ``*.mp3`` по mtime.

        :returns: число удалённых файлов. Ошибки доступа не пробрасываются —
        уборка кеша не должна ломать озвучку.
        """
        self._last_cache_trim = time.monotonic() if now is None else float(now)
        limit = max(0, int(cap))
        self._trim_parts()
        try:
            files = [path for path in self.cache_dir.glob("*.mp3") if path.is_file()]
        except OSError as exc:  # noqa: BLE001 - каталог может отсутствовать
            log.debug("TTS: не удалось прочитать кеш: %s", exc)
            return 0
        if len(files) <= limit:
            return 0

        def modified(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        files.sort(key=modified, reverse=True)
        removed = 0
        for path in files[limit:]:
            try:
                path.unlink()
                removed += 1
            except OSError as exc:  # noqa: BLE001 - файл мог исчезнуть
                log.debug("TTS: не удалось удалить %s: %s", path, exc)
        if removed:
            log.debug("TTS: кеш подрезан, удалено %d файлов (cap=%d)", removed, limit)
        return removed

    def _trim_parts(self) -> int:
        """Удаляет брошенные ``*.part`` (в т.ч. старый ``.mp3.part``).

        Активные попытки (зарегистрированные в :attr:`_active_parts`) не
        трогаем: их прямо сейчас пишет gTTS. Появиться без регистрации они
        могут только после таймаутной попытки, которую бросили.
        """
        try:
            parts = [path for path in self.cache_dir.glob("*.part") if path.is_file()]
        except OSError as exc:  # noqa: BLE001 - каталог может отсутствовать
            log.debug("TTS: не удалось прочитать .part: %s", exc)
            return 0
        removed = 0
        for path in parts:
            with self._parts_guard:
                if path in self._active_parts:
                    continue
            try:
                path.unlink()
                removed += 1
            except OSError as exc:  # noqa: BLE001 - файл мог исчезнуть
                log.debug("TTS: не удалось удалить %s: %s", path, exc)
        if removed:
            log.debug("TTS: удалено незавершённых синтезов: %d", removed)
        return removed

    def _maybe_trim_cache(self) -> None:
        """Подрезает кеш не чаще раза в :data:`CACHE_TRIM_INTERVAL` секунд."""
        now = time.monotonic()
        if now - self._last_cache_trim < CACHE_TRIM_INTERVAL:
            return
        self.trim_cache(now=now)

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

    def _speech_retry_policy(self):
        """Попытки, таймаут и задержки для синтеза ОДНОЙ фразы.

        Попыток — ``audio.speech_attempts`` (5) на любой тип сбоя. Разница
        только в паузах: обычный сбой (таймаут, 429, 5xx) лечится одной
        секундой, сетевой обрыв (DNS/отказ/обрыв Wi-Fi) — дольше, поэтому база
        задержки у него ``SPEECH_NETWORK_BACKOFF`` (1.5 с, до ~5 с между
        попытками, всего ~12 с ожидания). ``audio.speech_network_attempts``
        ограничивает сетевые попытки отдельно, если понадобится сдаваться
        раньше. Таймаут одной попытки — ``audio.speech_timeout`` (8 с), а не
        общий ``net.timeout``.
        """
        attempts = max(1, int(getattr(self.audio, "speech_attempts", 5) or 5))
        network_attempts = max(
            1,
            int(
                getattr(self.audio, "speech_network_attempts", None)
                or attempts
            ),
        )
        timeout = float(getattr(self.audio, "speech_timeout", 8.0) or 8.0)

        def attempts_for(exc: BaseException) -> int:
            """Сколько попыток дать этому типу ошибки."""
            return network_attempts if netutil.is_network_error(exc) else attempts

        def backoff_for(exc: BaseException) -> float:
            """База экспоненциальной паузы для этого типа ошибки."""
            if netutil.is_network_error(exc):
                return SPEECH_NETWORK_BACKOFF
            return float(getattr(self.net, "backoff", 1.0) or 1.0)

        return attempts, attempts_for, timeout, backoff_for

    @property
    def error_sound_path(self) -> Optional[Path]:
        """Файл-сигнал при отказе синтеза (``None`` — сигнала нет/нет файла)."""
        sound = getattr(self.audio, "error_sound", None)
        if not sound:
            return None
        path = Path(sound)
        return path if path.is_file() else None

    def _synthesize_attempt(self, text: str, lang: str, tmp_path: Path) -> None:
        """Одна попытка синтеза с ограничением сокета по умолчанию."""
        import socket

        from gtts import gTTS

        previous = socket.getdefaulttimeout()
        timeout = float(getattr(self.audio, "speech_timeout", 8.0) or 8.0)
        socket.setdefaulttimeout(timeout)
        try:
            try:
                engine = gTTS(text=text, lang=lang, timeout=timeout)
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
        gap_ms: float = DEFAULT_GAP_MS,
    ) -> None:
        """Озвучивает текст пофразово: синтез N+1 идёт во время речи N.

        ``volume`` — громкость объявления (0..100); ``None`` — использовать
        ``audio.player_volume``. ``wait_pad=False`` — не ждать хвостовой пад
        после конца фразы (нужно, когда следующая часть приветствия идёт следом).
        ``gap_ms`` — пауза между фразами.

        Порядок важен: пока gTTS синтезирует ПЕРВУЮ фразу (это долго), музыка
        играет как обычно — пауза/дукинг наступают уже после её готовности и
        держатся до конца последней фразы. Следующие фразы синтезируются
        параллельно с проигрыванием предыдущей.
        """
        phrases = split_sentences(text)
        if not phrases:
            raise TTSError("Пустой текст для озвучки")

        # Первая фраза — до ducking'а: музыка не должна замолкать на синтез.
        first_path = self.synthesize(phrases[0])

        def play(path: Path) -> None:
            """Играет фразу без собственного ducking'а (он открыт снаружи)."""
            self.play_file(path, duck=False, volume=volume, wait_pad=wait_pad)

        # Первая фраза передаётся явным аргументом: замыкание synth не должно
        # решать «кто первый вызвал» — при prefetch'е это могла быть фраза 1.
        kwargs = {
            "gap_ms": gap_ms,
            "first_path": first_path,
            "discard": self._discard_transient,
        }
        if duck:
            with self._ducked():
                run_sequence(phrases, self.synthesize, play, **kwargs)
        else:
            run_sequence(phrases, self.synthesize, play, **kwargs)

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

    # --- единый PCM-поток объявления -------------------------------------

    def open_writer(self) -> PcmWriter:
        """Открывает ОДИН поток ``pacat`` на всё объявление.

        Параметры потока — прежние: sink из ``audio.sink``, латентность
        ``audio.sample_latency_ms`` (менять её во время звука нельзя: у ALSA
        один аппаратный буфер). Второй поток параллельно не открывается.
        """
        return PcmWriter(
            device=getattr(self.audio, "sink", None),
            latency_ms=getattr(self.audio, "sample_latency_ms", None),
        )

    def pcm_command(
        self, path: Path, volume: Optional[int] = None
    ) -> List[str]:
        """Команда ``ffmpeg``, отдающая raw PCM (s16le) в stdout с громкостью.

        Формат/частота/каналы — те же константы, что у ``pacat`` (общий
        :func:`build_play_command`, без дублирования фильтров). Пад и
        стартовая задержка не нужны: поток уже открыт, а тишину между
        фразами пишет вызывающий. ``fade_ms=0`` обязателен: затухание делается
        через ``areverse``, т.е. ffmpeg декодировал бы фразу целиком до
        первого байта — это вернуло бы паузу на стыке.
        """
        chosen = (
            volume
            if volume is not None
            else getattr(self.audio, "player_volume", None)
        )
        return build_play_command(
            "ffmpeg",
            Path(path),
            volume=chosen,
            pad_ms=0,
            fade_ms=0,
            start_delay_ms=0,
        )

    def _wait_process_bounded(self, process, timeout: float) -> Optional[int]:
        """Ждёт процесс не дольше ``timeout``; ``None`` — не завершился.

        ``Popen.wait(timeout=...)`` может быть проигнорирован фейковым/зависшим
        процессом, поэтому ждём событие в daemon-нити, а не сам ``wait``.
        """
        done = threading.Event()
        result: Dict[str, Optional[int]] = {}

        def waiter() -> None:
            try:
                result["code"] = process.wait()
            except Exception:  # noqa: BLE001 - код вернём из returncode
                result["code"] = getattr(process, "returncode", None)
            finally:
                done.set()

        threading.Thread(target=waiter, name="ffmpeg-wait", daemon=True).start()
        if not done.wait(max(0.0, timeout)):
            return None
        return result.get("code")

    @staticmethod
    def _kill_quietly(process) -> None:
        """Убивает процесс, не пережидая его (ожидание — отдельно)."""
        try:
            process.kill()
        except Exception:  # noqa: BLE001 - процесс мог уже умереть
            pass

    def stream_file(self, path, writer, volume: Optional[int] = None) -> bool:
        """Декодирует файл и пишет его PCM в общий ``writer`` (блокирующе).

        Ошибка ``ffmpeg`` — warning и ``False`` (одна фраза могла не выйти,
        объявление продолжается); запустить ffmpeg не удалось — :class:`TTSError`.
        Временный файл длинной фразы удаляется и здесь (поток идёт мимо
        :meth:`play_file`, который обычно делает уборку).

        Чтение ограничено дедлайном: ``длительность файла + STREAM_READ_MARGIN``
        (для неизвестной длительности — ``audio.play_timeout``). Если ffmpeg
        замолчал, процесс убивается, метод возвращает ``False`` — вызывающий
        прерывает объявление, а не ждёт вечно. Файл проверяется ВНУТРИ
        ``try/finally``: временный файл убирается даже при отсутствии источника.
        """
        path = Path(path)
        process = None
        reaped = False
        stream = None
        try:
            if not path.is_file():
                raise TTSError(f"Аудиофайл не найден: {path}")
            command = self.pcm_command(path, volume)
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise TTSError(f"Команда не найдена: {command[0]}") from exc
            except OSError as exc:
                raise TTSError(
                    f"Не удалось запустить {command[0]}: {exc}"
                ) from exc

            stream = process.stdout
            if stream is None:  # pragma: no cover - защита от странного Popen
                raise TTSError("ffmpeg запущен без stdout")

            try:
                duration = _DURATION_CACHE.duration(path)
            except Exception as exc:  # noqa: BLE001 - ffprobe не обязателен
                log.debug("TTS: длительность %s недоступна: %s", path.name, exc)
                duration = None
            if duration is not None:
                limit = max(STREAM_MIN_TIMEOUT, float(duration) + STREAM_READ_MARGIN)
            else:
                cap = getattr(self.audio, "play_timeout", None)
                try:
                    limit = max(STREAM_MIN_TIMEOUT, float(cap or 0.0))
                except (TypeError, ValueError):
                    limit = STREAM_MIN_TIMEOUT
            deadline = time.monotonic() + limit

            # Читаем в отдельной нити: ``stream.read`` не умеет timeout, а
            # молчащий ffmpeg не должен держать нить объявления.
            chunks: "queue.Queue" = queue.Queue()
            end = object()

            def reader() -> None:
                try:
                    while True:
                        chunk = stream.read(_STREAM_CHUNK)
                        if not chunk:
                            break
                        chunks.put(("chunk", chunk))
                except BaseException as exc:  # noqa: BLE001 - передаём наверх
                    chunks.put(("error", exc))
                finally:
                    chunks.put(("end", end))

            threading.Thread(target=reader, name="tts-stream", daemon=True).start()

            timed_out = False
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    kind, value = chunks.get(timeout=remaining)
                except queue.Empty:
                    timed_out = True
                    break
                if kind == "end":
                    break
                if kind == "error":
                    raise TTSError(f"Чтение ffmpeg не удалось: {value}")
                writer.write(value)

            if timed_out:
                log.warning(
                    "TTS: чтение ffmpeg превысило %.1f с на фразе %s — "
                    "фраза прервана",
                    limit,
                    path.name,
                )
                self._kill_quietly(process)
                return False

            code = self._wait_process_bounded(process, STREAM_EXIT_TIMEOUT)
            reaped = True
            if code is None:
                log.warning(
                    "TTS: ffmpeg не завершился за %.1f с на фразе %s — убит",
                    STREAM_EXIT_TIMEOUT,
                    path.name,
                )
                self._kill_quietly(process)
                return False
            if code:
                detail = self._process_stderr(process) or str(code)
                log.warning(
                    "TTS: ffmpeg завершился с ошибкой (%s) на фразе %s — "
                    "она могла оборваться",
                    detail,
                    path.name,
                )
                return False
            return True
        finally:
            if process is not None and not reaped and process.poll() is None:
                self._kill_quietly(process)
            if process is not None and not reaped:
                self._wait_process_bounded(process, STREAM_EXIT_TIMEOUT)
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            self._discard_transient(path)

    def play_file(
        self,
        path: Path,
        duck: bool = False,
        volume: Optional[int] = None,
        wait_pad: bool = True,
        pad_ms: Optional[int] = None,
    ) -> None:
        """Проигрывает аудиофайл (mp3/ogg/wav) через выбранный движок.

        Движок выбирает ``audio.sample_player`` (по умолчанию ``ffmpeg``):

        - ``vlc`` — libvlc, если он доступен: ждём событие
          ``MediaPlayerEndReached`` (реальный конец звука), затем выдерживаем
          ``audio.sample_tail_ms`` явной тишины. Никаких ``areverse/adelay/
          apad`` и пада 1200 мс: буфер PA уже отдан libvlc;
        - ``ffmpeg`` (по умолчанию; также при недоступном VLC) — ``ffmpeg |
          pacat``: ffmpeg отдаёт PCM в stdout, нативный ``pacat`` дренит буфер
          при EOF; после обоих процессов — ``audio.sample_tail_ms``. Если
          ffmpeg нет, работают ``ffplay``/``paplay``/``aplay`` прежним путём с
          дренажом PA и падом ``audio.play_pad_ms``.

        Ducking/пауза MPD остаются обёрткой СНАРУЖИ воспроизведения: музыка
        приглушается/паузится до вызова движка и восстанавливается ТОЛЬКО
        после возврата (для VLC — после события конца и хвостовой тишины).
        Иначе ``MusicPauser`` снимает паузу MPD, а ``_DuckContext`` возвращает
        громкость музыки раньше времени — последние слова затираются.
        Временный файл некешируемой (длинной) фразы удаляется после проигрывания.

        ``pad_ms``/``wait_pad`` действуют только на ffmpeg-путь (в VLC-пути пада
        нет; хвост задаёт ``audio.sample_tail_ms``).
        """
        path = Path(path)
        if not path.is_file():
            raise TTSError(f"Аудиофайл не найден: {path}")

        duration = _DURATION_CACHE.duration(path)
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
            device=getattr(self.audio, "sink", None),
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
        return run_pipeline(ffmpeg_command, pacat_command, timeout)

    def _wait_pipeline_process(self, process, deadline: Optional[float]) -> str:
        """Ждёт процесс до общего дедлайна; ``ok``/``timeout`` (с kill)."""
        return wait_pipeline_process(process, deadline)

    def _kill_pipeline_process(self, process) -> None:
        """Убивает процесс и обязательно дожидается его (без зомби)."""
        return kill_pipeline_process(process)

    @staticmethod
    def _process_stderr(process) -> str:
        """Последняя строка stderr процесса (``""``, если прочитать нельзя)."""
        return process_stderr(process)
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

    def discard_transient(self, path) -> None:
        """Убирает временный файл длинной фразы (публичный алиас для аборта).

        Вызывается ``run_sequence`` через ``discard``: если фраза была
        синтезирована в prefetch, но объявление прервалось, её файл не должен
        остаться на диске до перезагрузки.
        """
        self._discard_transient(Path(path))

    def _discard_transient(self, path: Path) -> None:
        """Удаляет временный файл длинной фразы после проигрывания (если это он)."""
        if path not in self._transient:
            return
        self._transient.discard(path)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001 - уборка не критична
            log.debug("Не удалось удалить временный сэмпл %s: %s", path, exc)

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
        """Индекс sink-input MPD в PulseAudio (делегат в :attr:`_mixer_port`)."""
        return self._mixer_port.find_sink_input()

    def get_sink_input_volume(self, index: int) -> Optional[int]:
        """Громкость sink-input в процентах (делегат в :attr:`_mixer_port`)."""
        return self._mixer_port.get_volume(index)

    def set_sink_input_volume(self, index: int, percent: int) -> None:
        """Устанавливает громкость sink-input в процентах (0..150)."""
        self._mixer_port.set_volume(index, percent)

    def ducked(self):
        """Публичный контекст общего приглушения (писк поверх эфира)."""
        return self._ducked()

    def _ducked(self, restore: Optional[Callable[[int], None]] = None):
        """Контекстный менеджер: приглушает sink-input MPD и восстанавливает его.

        Обычный путь (``restore is None``) идёт через общий :attr:`_duck`:
        вложенные входы не читают громкость повторно и не снимают приглушение
        раньше последнего выхода.
        """
        return _DuckContext(self, restore)


class _DuckContext:
    """Фасад совместимости над общим рефкаунтом :class:`SharedDuck`.

    ``restore is None`` — обычный путь через ``TTS._duck`` (общий счётчик).
    Явный ``restore`` сохраняет прежнее поведение: независимый контекст,
    который на СВОЁМ выходе вызывает колбэк вместо ``set_sink_input_volume``.
    """

    def __init__(self, tts: TTS, restore: Optional[Callable[[int], None]] = None) -> None:
        self._tts = tts
        self._restore = restore
        self._index: Optional[int] = None
        self._original: Optional[int] = None

    def __enter__(self) -> "_DuckContext":
        if self._restore is None:
            self._tts._duck.__enter__()
            return self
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
        if self._restore is None:
            self._tts._duck.__exit__(exc_type, exc, tb)
            return
        if self._index is None or self._original is None:
            return
        self._restore(self._original)
