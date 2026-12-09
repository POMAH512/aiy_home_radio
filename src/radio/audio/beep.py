"""Единый писк нажатия: короткий сигнал, звучащий поверх эфира.

Писк - ровно один короткий процесс ``pacat`` на нажатие: PCM (s16le, стерео,
48 кГц) готовится в памяти, громкость применяется масштабированием сэмплов, без
PulseAudio-микшера. ``--latency-msec`` для писка маленький (120 мс): большой
буфер (500 мс, как у сэмплов) означал бы, что писк встаёт в конец буфера и
звучит с задержкой, а несколько нажатий выходят пачкой.

Горький опыт voiceHAT: появление любого нового sink-input роняет текущий поток
MPD на 0.4-0.5 с. Поэтому на время писка музыка приглушается (``ducker``):
провал карты становится неслышимым. Держать постоянный поток и доливать в него
тишину НЕЛЬЗЯ - буфер остаётся заполненным, и писки выстраиваются в очередь.

Если ``pacat`` недоступен, остаются нативные проигрыватели (``paplay`` →
``aplay``), а последним резервом - ``ffmpeg | pacat`` на один писк.

Писк не участвует в ducking/очереди объявлений: он звучит поверх музыки
(решение пользователя). Ошибки звука не пробрасываются - писк необязательная
обратная связь.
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

#: Нативные проигрыватели WAV в порядке предпочтения - только фолбэк.
_NATIVE_PLAYERS = ("paplay", "aplay")


def _configured_sink() -> Optional[str]:
    """Sink из ``audio.sink`` конфига (``None``, если конфиг недоступен).

    Вызывается один раз при создании общего сервиса: ``BeepService.shared()``
    не получает конфиг от владельца (``radio-control``/``radio-gpio``), поэтому
    читаем его так же, как остальные процессы - через :func:`load_config`.
    Ошибка чтения не должна ломать писк: просто играем в sink по умолчанию.
    """
    try:
        from ..config import load_config

        return getattr(load_config().audio, "sink", None)
    except Exception as exc:  # noqa: BLE001 - писк необязательная обратная связь
        log.debug("Писк: sink из конфига недоступен: %s", exc)
        return None

#: Формат постоянного потока: тот же, что у остальных сэмплов.
_PCM_RATE = 48000
_PCM_CHANNELS = 2

#: Предел проигрывания одного писка нативным плеером (файл ~0.1 с).
_NATIVE_TIMEOUT = 5.0
_PIPELINE_TIMEOUT = 5.0

#: Таймаут одного процесса ``pacat`` (писк 0.1 с + запас на старт).
_PACAT_TIMEOUT = 5.0

#: Латентность потока писка по умолчанию, мс. Мало намеренно: при 500 мс писк
#: ждёт заполнения буфера и звучит с задержкой, а серия нажатий - пачкой.
_BEEP_LATENCY_MS = 200

#: PA_VOLUME при 100% (``paplay --volume`` принимает именно эту шкалу).
_PA_VOLUME_MAX = 65536

#: Сколько писк считается звучащим после записи (для ``active``).
_ACTIVE_SECONDS = 0.4


class _NullContext:
    """Пустой контекстный менеджер (ducking не задан)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def _pa_volume(level: Optional[int]) -> Optional[int]:
    """Громкость 0..100 → шкала PulseAudio 0..65536 (``None`` - без опции).

    Только для фолбэка ``paplay``: PulseAudio трактует ``PA_VOLUME`` кубически,
    поэтому для линейной громкости нужен кубический корень (прямое
    ``level / 100 * 65536`` давало на 20% коэффициент 0.008 - писк не слышен).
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


class BeepService:
    """Генерирует писк и проигрывает его одним коротким процессом ``pacat``.

    Каждое нажатие - новый процесс с маленькой латентностью: так писк звучит
    сразу и нажатия не выстраиваются в очередь (постоянный поток с большим
    буфером копил писки и отдавал их пачкой).
    """

    #: Общий сервис процесса: один экземпляр на всё приложение.
    _shared: Optional["BeepService"] = None

    @classmethod
    def shared(
        cls,
        latency_ms: Optional[int] = None,
        path: Optional[Path] = None,
        ducker=None,
        sink: Optional[str] = None,
    ) -> "BeepService":
        """Общий экземпляр на процесс (кнопка и ``controller.beep`` - один поток)."""
        current = cls._shared
        if current is None or current._closed:
            if sink is None:
                sink = _configured_sink()
            current = cls(latency_ms, path, ducker=ducker, sink=sink)
            cls._shared = current
        elif ducker is not None:
            current.ducker = ducker
        return current

    def __init__(
        self,
        latency_ms: Optional[int] = None,
        path: Optional[Path] = None,
        ducker=None,
        announcing=None,
        sink: Optional[str] = None,
    ) -> None:
        self.path = (
            Path(path)
            if path is not None
            else tone.default_cache_dir() / tone.BEEP_FILENAME
        )
        #: Латентность потока писка (и ffmpeg-фолбэка); малое значение - залог
        #: того, что писк не ждёт заполнения буфера.
        self.latency_ms = _BEEP_LATENCY_MS if latency_ms is None else latency_ms
        #: Sink из ``audio.sink`` для ``pacat --device``. ``None``/
        #: ``@DEFAULT_SINK@``/``default`` - флаг не передаём (см. pacat).
        self.sink = sink
        #: Фабрика контекста приглушения музыки на время писка (``None`` - без).
        self.ducker = ducker
        #: Предикат «идёт объявление». Если он истинен, писк ПРОПУСКАЕТСЯ:
        #: второй ``pacat`` во время речи ломает единый ALSA-буфер. Пропуск, а
        #: не очередь: обратная связь нажатия не критична, а накопленные писки
        #: после длинного объявления звучали бы пачкой.
        self.announcing = announcing
        self._lock = threading.RLock()
        self._wav_lock = threading.Lock()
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
        """PCM, умноженный на громкость (0..100); ``None`` - без усиления."""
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

    # --- один процесс на писк ---------------------------------------------

    def _play_through_pacat(self, level: Optional[int]) -> bool:
        """Проигрывает писк отдельным процессом ``pacat`` (``False`` - не вышло).

        Новый процесс на каждый писк намеренно: постоянный поток с большим
        буфером копил писки и отдавал их пачкой с задержкой. Цена - появление
        sink-input на 0.1 с; его маскирует ducking музыки.
        """
        if shutil.which("pacat") is None:
            return False
        command = build_pacat_command(self.latency_ms, device=self.sink)
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("Писк: pacat не запустился: %s", exc)
            return False
        stdin = getattr(process, "stdin", None)
        if stdin is None:
            self._kill(process)
            return False
        try:
            stdin.write(self._scaled_pcm(level))
            stdin.close()
        except (OSError, ValueError, AttributeError) as exc:
            log.debug("Писк: запись в pacat не удалась: %s", exc)
            self._kill(process)
            return False
        try:
            process.wait(timeout=_PACAT_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.debug("Писк: pacat не завершился за %.0f с", _PACAT_TIMEOUT)
            self._kill(process)
            return False
        if getattr(process, "returncode", 0):
            log.debug("Писк: pacat вернул код %s", process.returncode)
            return False
        self._last_play = time.monotonic()
        return True

    @staticmethod
    def _kill(process) -> None:
        """Убивает процесс и дожидается его (без зомби)."""
        try:
            process.kill()
        except Exception:  # noqa: BLE001 - процесс мог уже умереть
            pass
        try:
            process.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass

    # --- воспроизведение -------------------------------------------------

    def _ducked(self):
        """Контекст приглушения музыки (если задан) - провал карты неслышим."""
        ducker = self.ducker
        if ducker is None:
            return _NullContext()
        try:
            return ducker()
        except Exception:  # noqa: BLE001 - писк не должен падать из-за ducking
            log.debug("Писк: ducking недоступен", exc_info=True)
            return _NullContext()

    def _announcing(self) -> bool:
        """Идёт ли объявление (сломанный предикат не мешает писку)."""
        predicate = self.announcing
        if predicate is None:
            return False
        try:
            return bool(predicate())
        except Exception:  # noqa: BLE001 - предикат не должен глушить писк
            log.debug("Писк: предикат объявления упал", exc_info=True)
            return False

    def play(self, volume: Optional[int] = None) -> None:
        """Блокирующе играет писк на громкости ``volume`` (кламп 0..100).

        Если задан :attr:`announcing` и объявление сейчас активно, писк
        пропускается без открытия ``pacat`` (см. докстринг модуля).
        """
        if self._closed:
            return
        if self._announcing():
            log.debug("Писк пропущен: идёт объявление")
            return
        level = _clamp_volume(volume)
        try:
            with self._ducked():
                if self._play_through_pacat(level):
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
        pacat_command = build_pacat_command(self.latency_ms, device=self.sink)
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
        """Готовит PCM и WAV заранее (поток больше не открывается).

        Раньше прогрев открывал постоянный ``pacat``; теперь каждый писк идёт
        своим коротким процессом, поэтому греть нечего - только PCM.
        Возвращает ``True``, если писк в принципе воспроизводим.
        """
        if self._closed:
            return False
        self._beep_pcm()
        self._ensure_wav()
        return shutil.which("pacat") is not None or resolve_native_player() is not None

    def stop(self) -> None:
        """Дожидается фоновых писков."""
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=0.5)

    def close(self) -> None:
        """Останавливает сервис (открытых потоков больше нет)."""
        with self._lock:
            self._closed = True
        self.stop()


def _clamp_volume(volume: Optional[int]) -> Optional[int]:
    """Громкость писка 0..100 (``None`` остаётся ``None`` - без усиления)."""
    if volume is None:
        return None
    try:
        return max(0, min(100, int(volume)))
    except (TypeError, ValueError):
        return None
