"""Озвучка через gTTS с кешем по sha256 и ducking'ом через PulseAudio.

Текст синтезируется онлайн (gTTS) и сохраняется в кеш как
``<sha256(text)>.mp3``. Синтез выполняется с повторами и ограничением времени
(см. :mod:`radio.netutil`).

Воспроизведение файлов (озвучка, джинглы, бипы) идёт одним путём: ``ffmpeg``
отдаёт сырой PCM в ``pacat`` (нативный клиент libpulse дренит буфер при EOF —
хвост не обрезается и нет провалов на voiceHAT). Каждый запуск ограничен
таймаутом, поэтому проигрывание не может «зависнуть». Целое
объявление (:meth:`radio.audio.session.AudioSession.speak_text`) при наличии
``ffmpeg`` идёт ОДНИМ потоком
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
from typing import Dict, List, Optional, Set

from . import netutil
from .audio.ducking import SharedDuck
from .audio.duration import DurationCache
from .audio.errors import TTSError
from .audio.mixer import PulseMixer
from .audio.pacat import (
    _ffprobe_duration,
    _playback_limit,
    build_play_command,
    build_sample_pipeline,
    ensure_sink_active,
    process_stderr,
    run_pipeline,
)
from .audio.pulse import (
    c_locale_env,
    parse_sink_input_index,  # noqa: F401 - реэкспорт для radio.init/тестов
    parse_sink_input_volume,  # noqa: F401 - реэкспорт для тестов
)
from .audio.stream import PcmWriter
from .config import AudioConfig, NetConfig

log = logging.getLogger(__name__)

#: Допустимые символы для «произносимого» текста (защита от мусора).
_SAFE_TEXT_RE = re.compile(r"\s+")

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

#: «Прогрев» звука перед первым объявлением после загрузки: сколько писать
#: тишины, сколько ждать отклика на одну запись и сколько попыток делать.
#: Нужен из-за «холодного» старта звука: первый поток ``pacat`` может встать
#: сразу после инициализации карты, и тогда приветствие повторялось бы целиком.
PREWARM_PROBE_MS = 600.0
PREWARM_TIMEOUT = 2.0
PREWARM_TRIES = 6
PREWARM_PAUSE = 0.7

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
                # Явные connect/read таймауты: обрывает и операцию, и сокет.
                engine = gTTS(text=text, lang=lang, timeout=(timeout, timeout))
            except TypeError:
                # Старая версия gTTS без параметра timeout — остаётся
                # socket.setdefaulttimeout выше.
                engine = gTTS(text=text, lang=lang)
            engine.save(str(tmp_path))
        finally:
            socket.setdefaulttimeout(previous)

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise TTSError("gTTS сохранил пустой файл")

    # --- воспроизведение -------------------------------------------------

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

        Перед открытием sink «будится» (``pactl suspend-sink 0``): после
        suspend-on-idle первый ``pacat`` на voiceHAT залипает на записи, и
        объявление повторяло бы фразу (см. :func:`ensure_sink_active`).
        """
        ensure_sink_active(getattr(self.audio, "sink", None), mixer=self._mixer())
        return PcmWriter(
            device=getattr(self.audio, "sink", None),
            latency_ms=getattr(self.audio, "sample_latency_ms", None),
        )

    def prewarm(
        self,
        tries: int = PREWARM_TRIES,
        probe_ms: float = PREWARM_PROBE_MS,
        timeout: float = PREWARM_TIMEOUT,
        pause: float = PREWARM_PAUSE,
    ) -> bool:
        """Прогревает звуковой тракт тишиной перед первым объявлением.

        На «холодном» старте (первый звук после pulseaudio и инициализации
        карты) поток ``pacat`` может встать сразу: запись не проходит до
        таймаута, объявление убивает поток и повторяет фразу — приветствие
        слышно дважды. Прогрев пишет тишину: зависание видно по таймауту, а
        повтор ничего не озвучивает. ``True`` — звук откликнулся.
        """
        for attempt in range(1, tries + 1):
            writer = None
            try:
                writer = self.open_writer()
                writer.write_silence(probe_ms, timeout=timeout)
                return True
            except Exception as exc:  # noqa: BLE001 - прогрев не критичен
                log.info(
                    "TTS: прогрев звука, попытка %d/%d не прошла (%s)",
                    attempt,
                    tries,
                    exc,
                )
                if pause > 0:
                    time.sleep(pause)
            finally:
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:  # noqa: BLE001
                        pass
        log.warning("TTS: прогрев звука не удался за %d попыток", tries)
        return False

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
        """Проигрывает аудиофайл (mp3/ogg/wav) через ``ffmpeg | pacat``.

        ffmpeg отдаёт PCM в stdout, нативный ``pacat`` дренит буфер при EOF;
        после обоих процессов — ``audio.sample_tail_ms``. Других путей нет:
        ``ffplay``/``paplay``/``aplay`` и libvlc с устройства убраны как
        проигрывавшие хуже (см. ``docs/WORKING.md``).

        Ducking/пауза MPD остаются обёрткой СНАРУЖИ воспроизведения: музыка
        приглушается/паузится до запуска пайплайна и восстанавливается ТОЛЬКО
        после завершения обоих процессов и хвостовой тишины. Иначе
        ``MusicPauser`` снимает паузу MPD, а ducking возвращает
        громкость музыки раньше времени — последние слова затираются.
        Временный файл некешируемой (длинной) фразы удаляется после проигрывания.
        """
        path = Path(path)
        if not path.is_file():
            raise TTSError(f"Аудиофайл не найден: {path}")

        duration = _DURATION_CACHE.duration(path)
        started = time.monotonic()
        try:
            chosen_volume = (
                volume if volume is not None else self.audio.player_volume
            )
            pad = (
                pad_ms
                if pad_ms is not None
                else getattr(self.audio, "play_pad_ms", None)
            )
            fade_ms = getattr(self.audio, "play_fade_ms", None)
            start_delay_ms = getattr(self.audio, "start_delay_ms", 150)
            self._play_via_pacat(
                path,
                duration,
                duck,
                chosen_volume,
                wait_pad,
                pad,
                fade_ms,
                start_delay_ms,
            )
        finally:
            self._log_playback_timing(time.monotonic() - started)
            self._discard_transient(path)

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

        Перед запуском sink «будится»: после suspend-on-idle первый ``pacat``
        на voiceHAT встаёт на записи и джингл/сэмпл терялся бы по таймауту
        (см. :func:`ensure_sink_active`).
        """
        ensure_sink_active(getattr(self.audio, "sink", None), mixer=self._mixer())
        return run_pipeline(ffmpeg_command, pacat_command, timeout)

    @staticmethod
    def _process_stderr(process) -> str:
        """Последняя строка stderr процесса (``""``, если прочитать нельзя)."""
        return process_stderr(process)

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

    def repair_music_volume(self, desired: int = 100) -> bool:
        """Ремонт, а не регулировка: 0% потока MPD → ``desired``.

        Пользовательская ручка громкости — только MPD (``mpc volume`` /
        ``control.set_volume``). Громкость sink-input в PulseAudio меняет
        исключительно ducking, строго парно (duck/unduck). Эта функция —
        страховка на случай, когда пара не сработала: PulseAudio
        (``module-stream-restore``) запоминает громкость потока, и если
        ducking оставил 0% (поток MPD пересоздан во время объявления),
        следующий поток стартует в тишину, хотя ``mpc volume`` показывает своё.

        Вызывается после старта воспроизведения и после каждого объявления:
        один ``pactl list``, дёшево.

        :returns: ``True``, если громкость была исправлена.
        """
        try:
            sink = self._mixer_port.find_sink_input()
            if sink is None:
                return False
            current = self._mixer_port.get_volume(sink)
            if current is None or int(current) > 0:
                return False
            log.warning(
                "TTS: громкость потока MPD была 0%% (sink-input #%s) — "
                "вернул %d%%",
                sink,
                desired,
            )
            self._mixer_port.set_volume(sink, int(desired))
            return True
        except Exception as exc:  # noqa: BLE001 - проверка не должна ломать звук
            log.debug("TTS: не удалось проверить громкость потока MPD: %s", exc)
            return False

    def ducked(self):
        """Публичный контекст общего приглушения (писк поверх эфира)."""
        return self._ducked()

    def _ducked(self):
        """Контекстный менеджер: приглушает sink-input MPD и восстанавливает его.

        Идёт через общий :attr:`_duck`: вложенные входы не читают громкость
        повторно и не снимают приглушение раньше последнего выхода.
        """
        return self._duck
