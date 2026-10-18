"""Озвучка через gTTS с кешем по sha256 и ducking'ом через PulseAudio.

Текст синтезируется онлайн (gTTS) и сохраняется в кеш как
``<sha256(text)>.mp3``. Синтез выполняется с повторами и ограничением времени
(см. :mod:`radio.netutil`).

Воспроизведение файлов (озвучка, джинглы, бипы) идёт через единый robust-плеер:
по умолчанию ``ffmpeg`` (вывод в PulseAudio с ``pa_stream_drain`` при закрытии —
хвост не обрезается), затем ``ffplay``, затем ``paplay``, затем ``aplay``. Каждый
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

log = logging.getLogger(__name__)

#: Допустимые символы для «произносимого» текста (защита от мусора).
_SAFE_TEXT_RE = re.compile(r"\s+")

#: Плееры в порядке предпочтения для режима ``auto``.
#: ``ffmpeg`` первым: его pulse-вывод сливает буфер при закрытии (хвост не режется).
_PLAYER_CANDIDATES = ("ffmpeg", "ffplay", "paplay", "aplay")

#: Предохранительный потолок проигрывания, сек (когда длительность неизвестна).
#: Щедрый: длинные фразы (погода и т.п.) не должны обрываться по таймауту.
_PLAY_TIMEOUT_CAP = 180.0

#: Минимальный лимит проигрывания, сек.
_PLAY_TIMEOUT_MIN = 5.0

#: Запас к длительности файла при расчёте лимита, сек.
_PLAY_TIMEOUT_MARGIN = 5.0

#: Хвостовой «пад», мс: дописываем в выход ffmpeg тишину ПОСЛЕ конца аудио, чтобы
#: PulseAudio, сбрасывающий ещё не отданный буфер при закрытии потока, терял
#: тишину, а не речь. Измеренный сброс PA достигает ~1.9 с, поэтому 3000 мс
#: (= 144000 сэмплов при 48 кГц — вариант, подтверждённый на слух на Pi).
#: Заменяется ``audio.play_pad_ms`` (env ``RADIO_AUDIO_PLAY_PAD_MS``).
_PLAY_PAD_MS = 3000

#: Затухание в конце ИСХОДНОГО аудио, мс: короткий fade-out убирает резкий шаг
#: последнего сэмпла (щелчок) у коротких джинглов/бипов, не заканчивающихся
#: тишиной. Реализовано через ``areverse,afade=t=in,areverse`` (см.
#: :func:`build_play_command`) — не требует точной длительности. ``0`` выключает.
#: Заменяется ``audio.play_fade_ms`` (env ``RADIO_AUDIO_PLAY_FADE_MS``).
_PLAY_FADE_MS = 40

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
) -> List[str]:
    """Собирает команду проигрывания для выбранного плеера.

    ``ffmpeg`` (авто-выбор) пишет в PulseAudio: ``ffmpeg -hide_banner -loglevel
    error -nostdin -i <file> -af <chain> -f pulse <device>``. Цепочка ``-af``
    строится В ЭТОМ порядке:

    1. ``volume=<factor>`` — только если задана громкость (0..100 → 0.00..1.00);
    2. ``aresample=48000`` — детерминированная частота, чтобы длина пада была
       ровно ``48000 * pad_s`` сэмплов;
    3. затухание в конце ИСХОДНОГО аудио (только если ``fade_ms`` > 0):
       ``areverse,afade=t=in:st=0:d=<fade_s>,areverse`` — разворот, короткий
       fade-in от нуля на развёрнутом сигнале (= fade-out на реальном конце),
       обратный разворот. Трюк с ``areverse`` не требует точной длительности:
       декодер режет LAME-паддинг, поэтому ``afade=t=out:st=<duration>`` стоял бы
       ЗА настоящим концом и щелчок не убрал бы. Убирает резкий шаг последнего
       сэмпла (напр. −23851 → 0) в конце джингла;
    4. ``apad=pad_len=<N>`` — тишина после конца аудио. PulseAudio при закрытии
       потока сбрасывает ещё не отданный буфер (~до 1.9 с); дописав тишину, мы
       теряем её, а не последние слова. Используется ТОЛЬКО ``pad_len``: у ffmpeg
       4.1.6 на устройстве нет ``pad_dur``/``whole_dur`` (падение при запуске).

    ``pad_ms`` — длина пада в мс (``None`` → :data:`_PLAY_PAD_MS`);
    ``fade_ms`` — длина затухания в мс (``None`` → :data:`_PLAY_FADE_MS`, ``0``
    выключает затухание). Для ``ffplay``/``paplay``/``aplay`` команда прежняя.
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
        filters.append("aresample=48000")
        fade_s = _play_fade_seconds(fade_ms)
        if fade_s > 0:
            filters.append("areverse")
            filters.append(f"afade=t=in:st=0:d={fade_s:.3f}")
            filters.append("areverse")
        pad_len = int(48000 * _play_pad_seconds(pad_ms))
        filters.append(f"apad=pad_len={pad_len}")
        command += ["-af", ",".join(filters), "-f", "pulse", _pulse_device(device)]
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
    """
    duration = _ffprobe_duration(path)
    if duration is None:
        base = float(cap) if cap and float(cap) > 0 else _PLAY_TIMEOUT_CAP
        return max(_PLAY_TIMEOUT_MIN, base)
    return max(
        _PLAY_TIMEOUT_MIN,
        duration + _PLAY_TIMEOUT_MARGIN + _play_pad_seconds(pad_ms),
    )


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

        cached = self.cache_path(text)
        if should_cache(text) and cached.is_file() and cached.stat().st_size > 0:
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
            return tmp_path
        tmp_path.replace(target)
        return target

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

    def play_file(
        self,
        path: Path,
        duck: bool = False,
        volume: Optional[int] = None,
        wait_pad: bool = True,
        pad_ms: Optional[int] = None,
    ) -> None:
        """Проигрывает аудиофайл (mp3/ogg/wav) через robust-плеер.

        Используется для озвучки, джинглов и бипов — все они проходят через
        один и тот же декодирующий плеер с ограничением времени (по умолчанию
        ``ffmpeg`` → PulseAudio). Метод НЕ возвращается раньше реального конца
        аудио: ffmpeg выходит, как только исчерпан ВХОД, не дожидаясь, пока PA
        доиграет выходной буфер, поэтому после плеера дожидаемся измеренной
        длительности (+ хвостовой запас ``audio.play_pad_ms``). Иначе
        ``control._with_pause`` снимает паузу MPD, а ``_DuckContext`` возвращает
        громкость музыки раньше времени — и последние слова затираются. Временный
        файл некешируемой (длинной) фразы удаляется после проигрывания.

        ``pad_ms`` переопределяет ``audio.play_pad_ms`` для ЭТОГО вызова (пад
        остаётся в аудиопотоке). ``wait_pad=False`` оставляет пад в потоке, но
        ждёт только измеренную длительность: следующая часть (например, второй
        джингл приветствия) стартует, пока тишина пада ещё доигрывается. Для
        объявлений/бипов оставляйте ``wait_pad=True``, иначе музыка снимется с
        паузы/восстановит громкость раньше реального конца.
        """
        path = Path(path)
        if not path.is_file():
            raise TTSError(f"Аудиофайл не найден: {path}")

        player = resolve_player(self.audio.player)
        if player is None:
            raise TTSError(
                "Не найден аудиопроигрыватель (нужен ffmpeg, ffplay, paplay "
                "или aplay; можно задать audio.player)"
            )

        chosen_volume = volume if volume is not None else self.audio.player_volume
        pad = pad_ms if pad_ms is not None else getattr(self.audio, "play_pad_ms", None)
        fade_ms = getattr(self.audio, "play_fade_ms", None)
        command = build_play_command(
            player,
            path,
            chosen_volume,
            getattr(self.audio, "sink", None),
            pad,
            fade_ms,
        )
        timeout = playback_timeout(path, self.audio.play_timeout, pad_ms=pad)

        duration = _ffprobe_duration(path)
        started = time.monotonic()
        try:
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
        finally:
            self._discard_transient(path)

    def _run_then_wait(
        self,
        command: List[str],
        timeout: Optional[float],
        duration: Optional[float],
        pad_ms: Optional[int],
        started: float,
        wait_pad: bool = True,
    ) -> None:
        """Запускает плеер и дожидается реального конца аудио (в ``finally``).

        Плеер (ffmpeg) возвращается, как только закончился вход, но PulseAudio
        ещё отдаёт выходной буфер. Дожидаемся ``duration + pad`` от старта —
        и при успехе, и при ошибке (``finally``). ``wait_pad=False`` — ждём
        только ``duration`` (пад остаётся в потоке, но следующая часть может
        начинаться, пока он доигрывается). Если длительность неизвестна
        (нет ffprobe) — не ждём.
        """
        tail = _play_pad_seconds(pad_ms) if wait_pad else 0.0
        try:
            self._run(command, timeout)
        finally:
            if duration is not None:
                remaining = duration + tail - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(remaining)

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

    def _run(self, command: List[str], timeout: Optional[float] = None) -> None:
        """Запускает проигрыватель, гарантированно завершаясь по таймауту."""
        try:
            subprocess.run(
                command,
                check=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exc:
            raise TTSError(f"Команда не найдена: {command[0]}") from exc
        except subprocess.TimeoutExpired as exc:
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
