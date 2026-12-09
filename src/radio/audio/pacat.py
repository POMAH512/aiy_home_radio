"""Сборка команд ffmpeg/pacat и запуск пайплайна воспроизведения."""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional

from .errors import TTSError
from .pulse import c_locale_env

#: Имя логгера сохранено прежним (``radio.tts``), чтобы вынос кода не менял
#: канал сообщений в логе.
log = logging.getLogger("radio.tts")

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

#: Хвостовой «пад» (тишина после конца аудио), мс - ГАРАНТИЯ против сброса
#: буфера PulseAudio: при закрытии потока PA выбрасывает ещё не отданный буфер
#: (до ~1.9 с). Пад в аудиопотоке теряется вместо последних сэмплов/слов.
#: 1200 мс - компромисс «слышно целиком / не слишком долго». Пад - нижняя
#: граница ожидания после завершения ``pacat``.
#: Заменяется ``audio.play_pad_ms`` (env ``RADIO_AUDIO_PLAY_PAD_MS``).
_PLAY_PAD_MS = 1200

#: Затухание в конце ИСХОДНОГО аудио, мс: короткий fade-out убирает резкий шаг
#: последнего сэмпла (щелчок) у коротких джинглов/бипов. Для коротких файлов
#: (и при неизвестной длительности) делается реверсом:
#: ``areverse,afade=t=in:st=0:d=<fade>,areverse`` - длительность файла не нужна
#: (mp3-заголовок может врать: у ``r2d2.mp3`` заявлено 1.2016 с, а декодируется
#: 0.993 с). Для длинных (``> _REVERSE_FADE_MAX_S``) - ``afade=t=out:st=...``.
#: ``0`` выключает. Заменяется ``audio.play_fade_ms`` (env
#: ``RADIO_AUDIO_PLAY_FADE_MS``).
_PLAY_FADE_MS = 40

#: Порог (сек), до которого fade-out ставится реверсом, а не по длительности:
#: для коротких сэмплов цена ``areverse`` - единицы мс и весь файл в памяти.
_REVERSE_FADE_MAX_S = 3.0

#: Таймаут вызова ffprobe, сек.
_FFPROBE_TIMEOUT = 5.0


def resolve_player(preference: str = "auto") -> Optional[str]:
    """Возвращает доступный плеер или ``None``.

    Оставлен для проверки готовности аудио в ``radio.init`` (``audio.player``).
    ``preference`` равное ``auto`` (или пустое) - первый доступный из
    ``ffmpeg`` → ``ffplay`` → ``paplay`` → ``aplay``. Иначе используется
    заданный плеер, если он есть в PATH.
    """
    if preference and preference != "auto":
        return preference if shutil.which(preference) else None
    for name in _PLAYER_CANDIDATES:
        if shutil.which(name):
            return name
    return None


def _explicit_device(device: Optional[str]) -> Optional[str]:
    """Имя sink для ``pacat --device`` или ``None``, если флаг не нужен.

    ``pacat`` понимает только РЕАЛЬНОЕ имя sink: ``--device=default`` и
    ``--device=@DEFAULT_SINK@`` он отвергает («Нет такого объекта»), поэтому
    для ``default``/``@DEFAULT_SINK@``/пустого значения флаг НЕ передаём вовсе
    (PulseAudio сам выберет sink по умолчанию).
    """
    value = "" if device is None else str(device).strip()
    if not value or value == "default" or value.startswith("@"):
        return None
    return value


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

    1. ``volume=<factor>`` - только если задана громкость (0..100 → 0.00..1.00);
    2. ``aresample=48000`` - детерминированная частота, чтобы длина пада была
       ровно ``48000 * pad_s`` сэмплов;
    3. ``adelay=<d>|<d>`` - короткая тишина в начале (только если ``d`` > 0),
       чтобы PulseAudio успел открыть поток до первых сэмплов речи: иначе
       начало фразы «съедается» на старте sink-input;
    4. затухание в конце ИСХОДНОГО аудио - убирает резкий шаг последнего
       сэмпла (щелчок). Для КОРОТКИХ файлов (``duration`` известна и
       ``<= _REVERSE_FADE_MAX_S``) и при ``duration is None`` используется
       реверс: ``areverse,afade=t=in:st=0:d=<fade>,areverse`` - позиция конца
       не зависит от длительности (у mp3 заголовок может врать, и
       ``afade=t=out:st=...`` тогда не срабатывает). Для длинных файлов
       (``> _REVERSE_FADE_MAX_S``) - прежний ``afade=t=out:st=<duration-fade>:
       d=<fade>``: декодировать минуты в память ради 40 мс не нужно;
    5. ``apad=pad_len=<N>`` - тишина после конца аудио. ``pacat`` дренит буфер
       при EOF, поэтому пад здесь - страховка от обрезки последних сэмплов.
       Используется ТОЛЬКО ``pad_len``: у ffmpeg 4.1.6 на устройстве нет
       ``pad_dur``/``whole_dur`` (падение при запуске).

    ``pad_ms`` - длина пада в мс (``None`` → :data:`_PLAY_PAD_MS`);
    ``fade_ms`` - длина затухания в мс (``None`` → :data:`_PLAY_FADE_MS`, ``0``
    выключает затухание); ``duration`` - длительность файла, сек (для коротких
    файлов не используется, см. п.4); ``start_delay_ms`` - тишина в начале, мс
    (``None``/``0`` - без задержки); ``device`` - оставлен для совместимости
    вызовов и игнорируется (устройство задаёт ``pacat``/дефолт PulseAudio).
    ``player`` также оставлен для совместимости: единственный поддерживаемый
    проигрыватель - ``ffmpeg`` (PCM в stdout для ``pacat``).
    """
    if player != "ffmpeg":
        raise ValueError(f"неподдерживаемый проигрыватель: {player}")
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(path),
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
            # врёт) - гасим хвост реверсом, не вычисляя позицию конца.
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


def build_pacat_command(
    latency_ms: Optional[int] = None, device: Optional[str] = None
) -> List[str]:
    """Команда ``pacat``: приём сырого PCM из stdin и вывод в PulseAudio.

    Нативный клиент libpulse дренит буфер при EOF (muxer ``-f pulse`` в
    ffmpeg на voiceHAT терял звук).
    ``latency_ms`` > 0 добавляет ``--latency-msec N``; ``0``/``None`` - не
    передаём (дефолт PulseAudio). ``device``- sink из конфига: флаг
    ``--device=<sink>`` добавляется ТОЛЬКО для реального имени. Для
    ``default``/``@DEFAULT_SINK@``/пустого значения флаг не передаём (иначе
    ``pacat`` падает с «Нет такого объекта»).
    """
    command = [
        "pacat",
        "--playback",
        "--raw",
        f"--format={_PCM_FORMAT}",
        f"--rate={_PCM_RATE}",
        f"--channels={_PCM_CHANNELS}",
    ]
    resolved = _explicit_device(device)
    if resolved:
        command.append(f"--device={resolved}")
    if latency_ms is not None:
        try:
            value = int(latency_ms)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            command += ["--latency-msec", str(value)]
    return command


#: Сколько ждать ``pactl suspend-sink`` при «разбуживании» sink'а, сек.
SINK_RESUME_TIMEOUT = 3.0


def sink_resume_target(device: Optional[str] = None) -> str:
    """Sink для ``pactl suspend-sink``: реальное имя либо ``@DEFAULT_SINK@``."""
    return _explicit_device(device) or "@DEFAULT_SINK@"


def ensure_sink_active(
    device: Optional[str] = None,
    mixer: str = "pactl",
    timeout: float = SINK_RESUME_TIMEOUT,
) -> bool:
    """Снимает suspend с sink'а перед воспроизведением (best-effort).

    Зачем: на voiceHAT (Pi 3) ALSA-sink после ``module-suspend-on-idle`` не
    просыпается штатно - первый ``pacat`` встаёт на записи
    (``alsa-sink.c: woken up with POLLOUT ... snd_pcm_avail() returned 0``),
    запись висит до ``write_timeout``, процесс убивают, и объявление/приветствие
    повторяет фразу целиком: пользователь слышит её дважды. Явный
    ``pactl suspend-sink <sink> 0`` возвращает sink в IDLE, и зависания не
    случается (проверено на устройстве 11.11.2026).

    Никогда не бросает: будильник не должен ронять объявление. ``True`` -
    ``pactl`` отработал без ошибки.
    """
    command = [mixer, "suspend-sink", sink_resume_target(device), "0"]
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=c_locale_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("sink resume: %s не отработал: %s", mixer, exc)
        return False
    if completed.returncode:
        log.debug("sink resume: %s вернул код %s", mixer, completed.returncode)
        return False
    return True


def build_sample_pipeline(
    path: Path,
    volume: Optional[int] = None,
    pad_ms: Optional[int] = None,
    fade_ms: Optional[int] = None,
    duration: Optional[float] = None,
    start_delay_ms: Optional[int] = None,
    latency_ms: Optional[int] = None,
    device: Optional[str] = None,
) -> tuple:
    """Пара команд ``(ffmpeg, pacat)`` для проигрывания сэмпла.

    ``ffmpeg`` декодирует файл, применяет фильтры и пишет PCM в stdout;
    ``pacat`` читает этот поток из stdin (см. :meth:`TTS._run_pipeline`).
    Перенаправление ``ffmpeg.stdout -> pacat.stdin`` делает вызывающий код.
    ``device`` - sink из ``audio.sink``: он попадает в ``pacat --device``
    (кроме ``default``/``@DEFAULT_SINK@``/пустого значения).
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
    return ffmpeg_command, build_pacat_command(latency_ms, device)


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

    ``duration is None`` - длительность неизвестна: возвращаем ``cap``
    (минимум :data:`_PLAY_TIMEOUT_MIN`). Иначе - ``duration + margin + pad``,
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
    ``duration + margin + pad``. ``audio.play_timeout`` - явный потолок для
    СЛУЧАЯ НЕИЗВЕСТНОЙ длительности (ffprobe не дал ответа), по умолчанию
    щедрый :data:`_PLAY_TIMEOUT_CAP`. Ниже :data:`_PLAY_TIMEOUT_MIN` не опускаемся.

    Если длительность уже известна вызывающему (``play_file``), используйте
    :func:`_playback_limit`: это избавляет от повторного запуска ffprobe
    (~0.5 с на Pi) перед каждым сэмплом.
    """
    return _playback_limit(_ffprobe_duration(path), cap, pad_ms)


def run_pipeline(
    ffmpeg_command: List[str],
    pacat_command: List[str],
    timeout: Optional[float] = None,
) -> bool:
    """Запускает ``ffmpeg | pacat``: PCM из stdout первого в stdin второго.

    Возвращает ``True`` при успехе. Ошибка ``pacat`` - warning и ``False``
    (звук мог не пойти, но не роняем поток объявлений); ошибка/таймаут
    ``ffmpeg`` - :class:`TTSError`. Оба процесса всегда дожидаются и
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
        ffmpeg_status = wait_pipeline_process(ffmpeg_proc, deadline)
        pacat_status = wait_pipeline_process(pacat_proc, deadline)

        if ffmpeg_status == "timeout" or pacat_status == "timeout":
            limit = f"{timeout:.0f} с" if timeout else "без лимита"
            raise TTSError(
                f"Проигрывание превысило лимит {limit} (ffmpeg|pacat)"
            )

        if getattr(pacat_proc, "returncode", 0):
            detail = process_stderr(pacat_proc) or str(
                pacat_proc.returncode
            )
            log.warning(
                "TTS: pacat завершился с ошибкой (%s) - звук сэмпла потерян",
                detail,
            )
            return False

        if getattr(ffmpeg_proc, "returncode", 0):
            detail = process_stderr(ffmpeg_proc) or str(
                ffmpeg_proc.returncode
            )
            raise TTSError(
                f"Ошибка воспроизведения (ffmpeg): {detail}"
            )
        return True
    finally:
        for process in (ffmpeg_proc, pacat_proc):
            if process is not None and process.poll() is None:
                kill_pipeline_process(process)


def wait_pipeline_process(process, deadline: Optional[float]) -> str:
    """Ждёт процесс до общего дедлайна; ``ok``/``timeout`` (с kill)."""
    if deadline is None:
        process.wait()
        return "ok"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        kill_pipeline_process(process)
        return "timeout"
    try:
        process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        kill_pipeline_process(process)
        return "timeout"
    return "ok"


def kill_pipeline_process(process) -> None:
    """Убивает процесс и обязательно дожидается его (без зомби)."""
    try:
        process.kill()
    except Exception:  # noqa: BLE001 - процесс мог уже умереть
        pass
    try:
        process.wait()
    except Exception:  # noqa: BLE001
        pass


def process_stderr(process) -> str:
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
