"""Единый писк нажатия: короткий сигнал, звучащий поверх эфира.

Штатный путь — **постоянный поток ``pacat``**: он открывается один раз и в него
пишется PCM писка. Это принципиально для voiceHAT: появление и исчезновение
любого нового sink-input (даже с файлом тишины) роняет текущий поток MPD на
0.4–0.5 с — слышно как «заикание» музыки. Замерено: три ``paplay`` подряд дают
10 провалов до 960 мс, а три записи в уже открытый ``pacat`` — ни одного
(единственный провал приходится на открытие/закрытие самого потока).

Громкость применяется масштабированием PCM (0..100), без PA и без новых
потоков. Если ``pacat`` недоступен, остаются нативные проигрыватели
(``paplay`` → ``aplay``), а последним резервом — ``ffmpeg | pacat`` на один
писк.

Писк не участвует в ducking/очереди объявлений: он пишется в свой поток и
звучит поверх музыки (решение пользователя). Ошибки звука не пробрасываются —
писк необязательная обратная связь.
"""

from __future__ import annotations

import logging
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from .. import tone
from .pacat import build_pacat_command, build_play_command, run_pipeline

log = logging.getLogger(__name__)

#: Нативные проигрыватели WAV в порядке предпочтения — только фолбэк.
_NATIVE_PLAYERS = ("paplay", "aplay")

#: Формат постоянного потока: тот же, что у остальных сэмплов.
_PCM_RATE = 48000
_PCM_CHANNELS = 2

#: Предел проигрывания одного писка нативным плеером (файл ~0.1 с).
_NATIVE_TIMEOUT = 5.0
_PIPELINE_TIMEOUT = 5.0

#: PA_VOLUME при 100% (``paplay --volume`` принимает именно эту шкалу).
_PA_VOLUME_MAX = 65536

#: Как часто доливать тишину в постоянный поток, сек. Поток не должен
#: недоигрываться, иначе PA считает его underrun.
_KEEPALIVE_SECONDS = 0.05

#: Тишина для подкачки (столько же, сколько интервал подкачки).
_SILENCE = b"\x00" * int(_PCM_RATE * _PCM_CHANNELS * 2 * _KEEPALIVE_SECONDS)

#: Сколько писк считается звучащим после записи (для ``active``).
_ACTIVE_SECONDS = 0.4


class _NullContext:
    """Пустой контекстный менеджер (ducking не задан)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def _pa_volume(level: Optional[int]) -> Optional[int]:
    """Громкость 0..100 → шкала PulseAudio 0..65536 (``None`` — без опции).

    Только для фолбэка ``paplay``: PulseAudio трактует ``PA_VOLUME`` кубически,
    поэтому для линейной громкости нужен кубический корень (прямое
    ``level / 100 * 65536`` давало на 20% коэффициент 0.008 — писк не слышен).
    """
    if level is None:
        return None
    try:
        value = int(level)
    except (TypeError, ValueError):
        return None
    value = max(0, min(100, value))
    if value <= 0:
        return 0
    return int(round(_PA_VOLUME_MAX * (value / 100.0) ** (1.0 / 3.0)))


def build_native_command(
    player: str, path: Path, volume: Optional[int] = None
) -> List[str]:
    """Команда нативного проигрывателя WAV (фолбэк, если нет ``pacat``)."""
    target = str(path)
    if player == "paplay":
        command = ["paplay"]
        level = _pa_volume(volume)
        if level is not None:
            command.append(f"--volume={level}")
        return command + [target]
    if player == "aplay":
        return ["aplay", "-q", target]
    raise ValueError(f"не нативный проигрыватель WAV: {player}")


def resolve_native_player() -> Optional[str]:
    """Первый доступный нативный проигрыватель WAV или ``None``."""
    for name in _NATIVE_PLAYERS:
        if shutil.which(name):
            return name
    return None


def build_stream_command(latency_ms: Optional[int] = None) -> List[str]:
    """Команда постоянного потока ``pacat`` для записи писков."""
    command = [
        "pacat",
        "--playback",
        "--raw",
        f"--format=s16le",
        f"--rate={_PCM_RATE}",
        f"--channels={_PCM_CHANNELS}",
    ]
    if latency_ms is not None:
        command.append(f"--latency-msec={int(latency_ms)}")
    return command


class BeepService:
    """Генерирует писк и пишет его в постоянный поток ``pacat``.

    Постоянный поток открывается лениво при первом писке и живёт до
    :meth:`close`: так нажатия не создают новых sink-input и не роняют музыку.
    """

    #: Общий сервис процесса: один поток ``pacat`` на всё приложение.
    _shared: Optional["BeepService"] = None

    @classmethod
    def shared(
        cls,
        latency_ms: Optional[int] = None,
        path: Optional[Path] = None,
        ducker=None,
    ) -> "BeepService":
        """Общий экземпляр на процесс (кнопка и ``controller.beep`` — один поток)."""
        current = cls._shared
        if current is None or current._closed:
            current = cls(latency_ms, path, ducker=ducker)
            cls._shared = current
        elif ducker is not None:
            current.ducker = ducker
        return current

    def __init__(
        self,
        latency_ms: Optional[int] = None,
        path: Optional[Path] = None,
        ducker=None,
    ) -> None:
        self.path = (
            Path(path)
            if path is not None
            else tone.default_cache_dir() / tone.BEEP_FILENAME
        )
        #: Латентность постоянного потока (и ffmpeg-фолбэка).
        self.latency_ms = latency_ms
        #: Фабрика контекста приглушения музыки на время писка (``None`` — без).
        self.ducker = ducker
        self._lock = threading.RLock()
        self._wav_lock = threading.Lock()
        self._stream = None
        self._keepalive: Optional[threading.Thread] = None
        self._threads: List[threading.Thread] = []
        self._pcm: Optional[bytes] = None
        self._scaled: Dict[int, bytes] = {}
        self._last_play = 0.0
        self._closed = False

    # --- состояние -------------------------------------------------------

    @property
    def active(self) -> bool:
        """True, пока писк ещё звучит (или играет фоновый поток)."""
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            if self._threads:
                return True
            return time.monotonic() - self._last_play < _ACTIVE_SECONDS

    # --- WAV (для фолбэка) ----------------------------------------------

    def _ensure_wav(self) -> bool:
        """Создаёт WAV, если файла нет (или он пуст); ошибки не пробрасывает."""
        try:
            if self.path.is_file() and self.path.stat().st_size > 0:
                return True
        except OSError:
            pass
        with self._wav_lock:
            try:
                if self.path.is_file() and self.path.stat().st_size > 0:
                    return True
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tone.write_tone_wav(
                    self.path,
                    seconds=tone.BEEP_SECONDS,
                    freq=tone.BEEP_FREQ,
                    amplitude=tone.BEEP_AMPLITUDE,
                )
                return True
            except Exception as exc:  # noqa: BLE001 - звук не критичен
                log.debug("Писк: не удалось создать WAV %s: %s", self.path, exc)
                return False

    # --- PCM -------------------------------------------------------------

    def _beep_pcm(self) -> bytes:
        """PCM писка (s16le, стерео 48к), генерируется один раз."""
        with self._lock:
            if self._pcm is None:
                self._pcm = tone.make_beep_pcm(
                    seconds=tone.BEEP_SECONDS,
                    freq=tone.BEEP_FREQ,
                    amplitude=tone.BEEP_AMPLITUDE,
                    rate=_PCM_RATE,
                    channels=_PCM_CHANNELS,
                )
            return self._pcm

    def _scaled_pcm(self, level: Optional[int]) -> bytes:
        """PCM, умноженный на громкость (0..100); ``None`` — без усиления."""
        if level is None or level >= 100:
            return self._beep_pcm()
        with self._lock:
            cached = self._scaled.get(level)
            if cached is not None:
                return cached
            raw = self._beep_pcm()
            values = struct.unpack("<%dh" % (len(raw) // 2), raw)
            factor = max(0, int(level)) / 100.0
            scaled = struct.pack(
                "<%dh" % len(values),
                *[int(value * factor) for value in values],
            )
            self._scaled[level] = scaled
            return scaled

    # --- постоянный поток -------------------------------------------------

    def _start_stream(self) -> bool:
        """Открывает постоянный поток ``pacat`` (один раз)."""
        if shutil.which("pacat") is None:
            return False
        try:
            self._stream = subprocess.Popen(
                build_stream_command(self.latency_ms),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("Писк: pacat не запустился: %s", exc)
            self._stream = None
            return False
        self._keepalive = threading.Thread(
            target=self._keep_stream, name="beep-stream", daemon=True
        )
        self._keepalive.start()
        return True

    def _keep_stream(self) -> None:
        """Доливает тишину, чтобы поток не недоигрывался и не умирал."""
        while not self._closed:
            with self._lock:
                stream = self._stream
            if stream is None or stream.poll() is not None:
                return
            stdin = stream.stdin
            if stdin is None:
                return
            try:
                stdin.write(_SILENCE)
                stdin.flush()
            except (OSError, ValueError):
                return
            time.sleep(_KEEPALIVE_SECONDS)

    def _close_stream(self) -> None:
        """Закрывает постоянный поток (только при остановке сервиса)."""
        with self._lock:
            stream, self._stream = self._stream, None
            keepalive, self._keepalive = self._keepalive, None
        if keepalive is not None and keepalive.is_alive():
            keepalive.join(timeout=1.0)
        if stream is None:
            return
        try:
            if stream.stdin is not None:
                stream.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            stream.terminate()
            stream.wait(timeout=1.0)
        except Exception:  # noqa: BLE001 - процесс мог уже умереть
            try:
                stream.kill()
            except Exception:  # noqa: BLE001
                pass

    def _write_stream(self, level: Optional[int]) -> bool:
        """Пишет писк в постоянный поток; ``False`` — поток недоступен."""
        with self._lock:
            if self._stream is None or self._stream.poll() is not None:
                self._stream = None
                if not self._start_stream():
                    return False
            stream = self._stream
        stdin = getattr(stream, "stdin", None)
        if stdin is None:
            return False
        try:
            stdin.write(self._scaled_pcm(level))
            stdin.flush()
        except (OSError, ValueError, AttributeError) as exc:
            log.debug("Писк: запись в поток не удалась: %s", exc)
            return False
        self._last_play = time.monotonic()
        return True

    # --- воспроизведение -------------------------------------------------

    def _ducked(self):
        """Контекст приглушения музыки (если задан) — провал карты неслышим."""
        ducker = self.ducker
        if ducker is None:
            return _NullContext()
        try:
            return ducker()
        except Exception:  # noqa: BLE001 - писк не должен падать из-за ducking
            log.debug("Писк: ducking недоступен", exc_info=True)
            return _NullContext()

    def play(self, volume: Optional[int] = None) -> None:
        """Блокирующе играет писк на громкости ``volume`` (кламп 0..100)."""
        if self._closed:
            return
        level = _clamp_volume(volume)
        try:
            with self._ducked():
                if self._write_stream(level):
                    return
            if self._play_native(level):
                return
            self._play_pipeline(level)
        except Exception as exc:  # noqa: BLE001 - писк не должен ронять сервис
            log.debug("Писк: не удалось воспроизвести: %s", exc)

    def _play_native(self, level: Optional[int]) -> bool:
        """Фолбэк: нативные проигрыватели WAV по порядку."""
        if not self._ensure_wav():
            return False
        for player in _NATIVE_PLAYERS:
            if shutil.which(player) is None:
                continue
            command = build_native_command(player, self.path, volume=level)
            try:
                result = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=_NATIVE_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                log.debug("Писк: %s не запустился: %s", player, exc)
                continue
            if not getattr(result, "returncode", 0):
                return True
            log.debug("Писк: %s вернул код %s", player, result.returncode)
        return False

    def _play_pipeline(self, level: Optional[int]) -> None:
        """Последний резерв: ``ffmpeg | pacat`` на один писк."""
        if not self._ensure_wav():
            return
        ffmpeg_command = build_play_command(
            "ffmpeg",
            self.path,
            volume=level,
            duration=None,
            pad_ms=0,
        )
        pacat_command = build_pacat_command(self.latency_ms)
        run_pipeline(ffmpeg_command, pacat_command, timeout=_PIPELINE_TIMEOUT)

    def start(self, volume: Optional[int] = None) -> None:
        """Запускает писк в фоне (не блокирует колбэк кнопки)."""
        with self._lock:
            if self._closed:
                return
            thread = threading.Thread(
                target=self._run, args=(volume,), name="beep", daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def _run(self, volume: Optional[int]) -> None:
        try:
            self.play(volume)
        except Exception as exc:  # noqa: BLE001 - писк не должен ронять поток
            log.debug("Писк: фоновая ошибка: %s", exc)
        finally:
            with self._lock:
                try:
                    self._threads.remove(threading.current_thread())
                except ValueError:
                    pass

    def warm(self) -> bool:
        """Открывает постоянный поток заранее.

        Первое открытие sink-input роняет текущий поток MPD на ~0.5 с на
        voiceHAT. Прогрев при старте сервиса переносит этот единственный
        провал на запуск (когда эфир обычно ещё тих), и первое нажатие уже
        звучит без задержки.
        """
        with self._lock:
            if self._closed or shutil.which("pacat") is None:
                return False
            if self._stream is not None and self._stream.poll() is None:
                return True
            self._stream = None
            return self._start_stream()

    def stop(self) -> None:
        """Дожидается фоновых писков, поток оставляет открытым."""
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=0.5)

    def close(self) -> None:
        """Останавливает сервис и закрывает постоянный поток."""
        with self._lock:
            self._closed = True
        self.stop()
        self._close_stream()


def _clamp_volume(volume: Optional[int]) -> Optional[int]:
    """Громкость писка 0..100 (``None`` остаётся ``None`` — без усиления)."""
    if volume is None:
        return None
    try:
        return max(0, min(100, int(volume)))
    except (TypeError, ValueError):
        return None
