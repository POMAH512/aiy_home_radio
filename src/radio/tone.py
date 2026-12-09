"""Тон переменной громкости для удержания кнопки (без зависимостей от Pi).

Модуль общий для боевого сервиса (``radio.gpio_io``) и тренажёра
(``tools/button_test.py``): генерирует длинный моно-WAV с синусом, находит
проигрыватель (``paplay`` → ``ffplay`` → ``aplay``) и умеет менять громкость
уже играющего тона через PulseAudio (``pactl set-sink-input-volume``), чтобы
он следовал за громкостью плеера без перезапуска.

Все ошибки звука проглатываются: тон - необязательная обратная связь и не
должен ронять сервис.
"""

from __future__ import annotations

import array
import logging
import math
import os
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Optional

from .audio.pulse import parse_sink_input_by_pid

log = logging.getLogger(__name__)

#: Частота тона (Гц) и параметры WAV по умолчанию.
TONE_FREQ = 882.0
TONE_SECONDS = 35.0
TONE_AMPLITUDE = 0.9
TONE_RATE = 44100
#: Имя файла тона во временном каталоге.
TONE_FILENAME = "radio_tone.wav"

#: Легаси-писк короткого нажатия (прежний mp3-бип приложения).
BEEP_FREQ = 3748.0
BEEP_SECONDS = 0.104
BEEP_AMPLITUDE = 0.177
BEEP_FILENAME = "radio_beep.wav"


def default_cache_dir() -> Path:
    """Постоянный каталог для сгенерированных WAV (вместо ``/tmp``).

    ``/tmp`` - tmpfs: файл исчезает при перезагрузке и при чистке ``/tmp``,
    из-за чего писк пропадал. XDG-кэш переживает и то, и другое.
    """
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "aiy-radio"


def write_tone_wav(
    path,
    seconds: float = TONE_SECONDS,
    freq: float = TONE_FREQ,
    amplitude: float = TONE_AMPLITUDE,
    rate: int = TONE_RATE,
) -> str:
    """Пишет моно-16бит WAV с синусом и возвращает путь.

    Частота подгоняется под целое число сэмплов в периоде (``rate / period``),
    поэтому повтор блока идёт без разрыва фазы. На краях - фейды 10 мс, чтобы
    не было щелчка.
    """
    path = str(path)
    period = max(1, int(round(rate / float(freq))))
    scale = float(amplitude) * 32767.0
    unit = [int(math.sin(2.0 * math.pi * i / period) * scale) for i in range(period)]
    frames = int(rate * float(seconds))
    samples = (unit * (frames // len(unit) + 1))[:frames]
    fade = min(len(samples) // 2, int(rate * 0.01))
    for i in range(fade):
        k = i / fade
        samples[i] = int(samples[i] * k)
        samples[-1 - i] = int(samples[-1 - i] * k)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(array.array("h", samples).tobytes())
    return path


def find_player() -> Optional[str]:
    """Ищет проигрыватель WAV: paplay (PulseAudio) → ffplay → aplay."""
    for name in ("paplay", "ffplay", "aplay"):
        if shutil.which(name):
            return name
    return None


def parse_sink_input(text: str, pid: int) -> Optional[int]:
    """Id sink-input процесса ``pid`` из ``pactl list sink-inputs``; иначе ``None``."""
    return parse_sink_input_by_pid(text, pid)


def make_beep_pcm(
    seconds: float = BEEP_SECONDS,
    freq: float = BEEP_FREQ,
    amplitude: float = BEEP_AMPLITUDE,
    rate: int = 48000,
    channels: int = 2,
) -> bytes:
    """PCM (s16le, ``channels`` каналов) для писка - без WAV-файла.

    Нужен постоянному потоку ``pacat``: писк пишется прямо в уже открытый
    sink-input. Фейды по краям - те же 10 мс, чтобы не было щелчка.
    """
    rate = max(1, int(rate))
    channels = max(1, int(channels))
    period = max(1, int(round(rate / float(freq))))
    scale = float(amplitude) * 32767.0
    unit = [int(math.sin(2.0 * math.pi * i / period) * scale) for i in range(period)]
    frames = int(rate * float(seconds))
    samples = (unit * (frames // len(unit) + 1))[:frames]
    fade = min(len(samples) // 2, int(rate * 0.01))
    for i in range(fade):
        k = i / fade
        samples[i] = int(samples[i] * k)
        samples[-1 - i] = int(samples[-1 - i] * k)
    if channels > 1:
        samples = [value for value in samples for _ in range(channels)]
    return array.array("h", samples).tobytes()


def make_beep(directory=None) -> Optional["Tone"]:
    """Готовый легаси-писк или ``None``, если проигрывателя нет."""
    player = find_player()
    if player is None:
        return None
    base = Path(directory) if directory is not None else default_cache_dir()
    return Tone(
        path=base / BEEP_FILENAME,
        player=player,
        seconds=BEEP_SECONDS,
        freq=BEEP_FREQ,
        amplitude=BEEP_AMPLITUDE,
    )


class Tone:
    """Длинный тон, громкость которого следует за громкостью плеера.

    ``start(volume)`` запускает проигрыватель WAV на заданной громкости,
    ``set_volume(volume)`` меняет громкость уже играющего потока через
    PulseAudio (если sink-input не найден - перезапускает тон), ``stop()``
    останавливает. Потокобезопасен; наружу исключения не бросает.
    """

    def __init__(
        self,
        path=None,
        player: Optional[str] = None,
        directory=None,
        seconds: float = TONE_SECONDS,
        freq: float = TONE_FREQ,
        amplitude: float = TONE_AMPLITUDE,
        rate: int = TONE_RATE,
    ) -> None:
        if path is None:
            base = Path(directory) if directory is not None else default_cache_dir()
            path = base / TONE_FILENAME
        self.path = str(path)
        self.player = find_player() if player is None else player
        self._seconds = seconds
        self._freq = freq
        self._amplitude = amplitude
        self._rate = rate
        self._process = None
        self._wav_ready = False
        self._lock = threading.RLock()
        if self.player is not None:
            self._ensure_wav()

    # --- состояние -------------------------------------------------------

    @property
    def active(self) -> bool:
        """True, пока процесс тона запущен и ещё не завершился."""
        with self._lock:
            process = self._process
            if process is None:
                return False
            try:
                return process.poll() is None
            except Exception:  # noqa: BLE001 - «не знаем» считаем остановленным
                return False

    # --- WAV/команда -----------------------------------------------------

    def _ensure_wav(self) -> bool:
        """Готовит WAV один раз; при ошибке возвращает False (без исключения).

        Файл пересоздаётся, если его удалили из временного каталога (tmpfs
        очищается при перезагрузке и при обслуживании ``/tmp``): иначе
        ``_wav_ready`` врал бы и писк молча пропадал.
        """
        if self._wav_ready and Path(self.path).is_file():
            return True
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            write_tone_wav(
                self.path,
                seconds=self._seconds,
                freq=self._freq,
                amplitude=self._amplitude,
                rate=self._rate,
            )
            self._wav_ready = True
            return True
        except Exception as exc:  # noqa: BLE001 - звук не критичен
            log.debug("тон: не удалось создать WAV %s: %s", self.path, exc)
            return False

    def _command(self, volume=None):
        """Команда проигрывателя для текущего плеера и громкости."""
        if self.player == "paplay":
            command = ["paplay"]
            if volume is not None:
                # paplay --volume в PA_VOLUME (65536 = 100%).
                level = max(0, min(65536, int(65536 * float(volume) / 100.0)))
                command.append("--volume=%d" % level)
            command.append(self.path)
            return command
        if self.player == "ffplay":
            return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", self.path]
        return ["aplay", "-q", self.path]

    # --- управление ------------------------------------------------------

    def start(self, volume=None) -> None:
        """Запускает тон на громкости ``volume`` (если ещё не играет)."""
        with self._lock:
            # Завершившийся процесс больше не занимает «слот»: иначе после
            # первого короткого писка новый уже никогда бы не запустился.
            if self._process is not None and self._process.poll() is not None:
                self._process = None
            if self._process is not None or self.player is None:
                return
            if not self._ensure_wav():
                return
            try:
                self._process = subprocess.Popen(
                    self._command(volume),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:  # noqa: BLE001 - звук не критичен
                self._process = None
                log.debug("тон: не удалось запустить %s: %s", self.player, exc)

    def _sink_input_id(self) -> Optional[int]:
        """Id sink-input нашего процесса (только paplay) или ``None``."""
        process = self._process
        if process is None or self.player != "paplay":
            return None
        try:
            pid = int(process.pid)
        except Exception:  # noqa: BLE001
            return None
        try:
            result = subprocess.run(
                ["pactl", "list", "sink-inputs"],
                capture_output=True,
                text=True,
                timeout=2,
            )
        except Exception as exc:  # noqa: BLE001 - pactl может отсутствовать
            log.debug("тон: pactl list не удался: %s", exc)
            return None
        return parse_sink_input(getattr(result, "stdout", "") or "", pid)

    def set_volume(self, volume) -> None:
        """Ставит играющему тону громкость плеера (без тона - ничего)."""
        if volume is None:
            return
        try:
            level = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            return
        with self._lock:
            if self._process is None:
                return
            try:
                sink = self._sink_input_id()
                if sink is not None:
                    subprocess.run(
                        ["pactl", "set-sink-input-volume", str(sink), "%d%%" % level],
                        capture_output=True,
                        text=True,
                        timeout=2,
                    )
                    return
            except Exception as exc:  # noqa: BLE001 - звук не критичен
                log.debug("тон: не удалось сменить громкость: %s", exc)
            # sink-input не нашли - перезапускаем тон уже с нужной громкостью.
            try:
                self._stop_locked()
                self._start_locked(level)
            except Exception as exc:  # noqa: BLE001
                log.debug("тон: перезапуск на громкости %s не удался: %s", level, exc)

    def _start_locked(self, volume=None) -> None:
        """Запуск без захвата блокировки (вызывается из ``set_volume``)."""
        if self._process is not None or self.player is None:
            return
        if not self._ensure_wav():
            return
        self._process = subprocess.Popen(
            self._command(volume),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _stop_locked(self) -> None:
        """Остановка без захвата блокировки."""
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=0.3)
        except Exception as exc:  # noqa: BLE001 - процесс мог уже умереть
            log.debug("тон: остановка не удалась: %s", exc)

    def stop(self) -> None:
        """Останавливает тон (terminate, ожидание ≤0.3 с)."""
        with self._lock:
            self._stop_locked()

    def close(self) -> None:
        """Синоним :meth:`stop` (ресурсы процесса)."""
        self.stop()
