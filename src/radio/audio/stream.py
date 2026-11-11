"""Единый PCM-поток объявления: один ``pacat`` на ВСЁ объявление.

Причина: отдельный ``pacat`` на каждую фразу добавлял к паузе между фразами
латентность вывода (``--latency-msec``), т.е. ~200-250 мс «эха» стыка даже при
``gap_ms=0``. Здесь объявление пишется в ОДИН уже открытый поток: фразы идут
подряд без перезапуска sink-input.

Железный инвариант voiceHAT (не менять): у ALSA-PCM один аппаратный буфер,
``max_latency`` sink'а PulseAudio = минимум по потокам, латентность нельзя
менять во время звука. Поэтому ``--latency-msec`` остаётся прежним
(``audio.sample_latency_ms``), второй поток параллельно не открывается, и
keepalive-тишина не доливается. Пейсинг — backpressure ``pacat`` на stdin:
:meth:`PcmWriter.write` блокирующий, никаких ``sleep``.

Дедлайны: оба блокирующих места (запись в stdin и ожидание процесса) ограничены
по времени, чтобы зависший ``pacat`` не держал нить объявления вечно. ``stderr``
читается отдельной daemon-нитью и хранит последние строки: ``PIPE`` без
читателя заполняется (64 КБ) и блокирует процесс, а ``DEVNULL`` лишил бы
диагностики (нужна причина ненулевого кода возврата).
"""

from __future__ import annotations

import logging
import subprocess
import threading
from collections import deque
from typing import Any, Callable, Dict, Optional

from .pacat import (
    _PCM_CHANNELS,
    _PCM_FORMAT,
    _PCM_RATE,
    _explicit_device,
    build_pacat_command,
)

log = logging.getLogger("radio.tts")

#: Ширина сэмпла формата ``s16le``, байт.
DEFAULT_SAMPLE_WIDTH = 2

#: Сколько ждать завершения ``pacat`` в :meth:`PcmWriter.close`, сек.
DEFAULT_CLOSE_TIMEOUT = 5.0

#: Сколько ждать после ``kill()``, сек (ограничено сверху close-таймаутом).
DEFAULT_KILL_TIMEOUT = 1.0

#: Предел одной блокирующей записи в stdin, сек. audiostream 64 КБ при 48 кГц
#: стерео — это ~0.34 с звука; 10 с означают, что ``pacat`` реально завис.
DEFAULT_WRITE_TIMEOUT = 10.0

#: Сколько последних строк stderr храним для warning'а.
STDERR_TAIL_LINES = 5


class PcmStreamError(RuntimeError):
    """Поток ``pacat`` не открылся, оборвался или завис при записи."""


def build_stream_command(
    device: Optional[str] = None,
    latency_ms: Optional[int] = None,
    rate: int = _PCM_RATE,
    channels: int = _PCM_CHANNELS,
) -> list:
    """Команда ``pacat`` для длинного потока: тот же формат, что у сэмплов.

    ``rate``/``channels`` обязаны совпадать с тем, что отдаёт ``ffmpeg``
    (см. :func:`radio.audio.pacat.build_play_command`): поток один, и его
    параметры нельзя пересобрать на ходу без провала звука.
    """
    command = build_pacat_command(latency_ms)
    # Формат/частота/каналы уже в команде; при явных значениях заменяем их,
    # чтобы команда и записываемые байты гарантированно совпадали.
    command = [
        part
        for part in command
        if not part.startswith(("--format=", "--rate=", "--channels=", "--device="))
    ] + [
        f"--format={_PCM_FORMAT}",
        f"--rate={int(rate)}",
        f"--channels={int(channels)}",
    ]
    # ``--device`` понимает только РЕАЛЬНОЕ имя sink'а: ``--device=default``
    # pacat отвергает («Ошибка потока: Нет такого объекта»), поэтому при
    # @DEFAULT_SINK@/пустом значении флаг не передаём вовсе.
    resolved = _explicit_device(device)
    if resolved:
        command.append(f"--device={resolved}")
    return command


class _StderrTail:
    """Фоновая читка stderr с сохранением последних строк.

    ``read()`` без размера читает до EOF и при этом постоянно вычерпывает трубу:
    процесс не блокируется на заполненном буфере. Поток daemon — если процесс
    убит, читка завершится сама, ожидание объявления не продлевается.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._lines: deque = deque(maxlen=STDERR_TAIL_LINES)
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Запускает читку (идемпотентно)."""
        if self._stream is None or self._thread is not None:
            return
        thread = threading.Thread(
            target=self._read, name="pacat-stderr", daemon=True
        )
        self._thread = thread
        thread.start()

    def _read(self) -> None:
        try:
            data = self._stream.read()
        except Exception:  # noqa: BLE001 - диагностика не критична
            return
        if isinstance(data, bytes):
            data = data.decode("utf-8", "replace")
        lines = [line.strip() for line in str(data or "").splitlines() if line.strip()]
        if lines:
            self._lines.extend(lines[-STDERR_TAIL_LINES:])

    def tail(self) -> str:
        """Последняя непустая строка stderr (``""``, если ничего не пришло)."""
        return self._lines[-1] if self._lines else ""

    def join(self, timeout: float) -> None:
        """Дожидается читки не дольше ``timeout`` (после смерти процесса)."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(max(0.0, timeout))


class PcmWriter:
    """Контекстный менеджер: ``pacat --playback`` с PCM в stdin.

    Один экземпляр = один sink-input на всё объявление. ``write`` блокирующий:
    когда буфер PulseAudio заполнен, ``pacat`` перестаёт читать stdin, и мы
    ждём — это и есть пейсинг без ``sleep``. У ожидания есть верхний предел
    (``write_timeout``): зависший процесс не должен держать нить объявления.

    ``device`` — sink из конфига (``@DEFAULT_SINK@``/``None`` → ``default``);
    ``latency_ms`` — ``audio.sample_latency_ms`` (на устройстве 200). Оба
    параметра НЕ меняются во время звука.

    :meth:`close` ограничен ``timeout`` (по умолчанию 5 с): сначала процессу
    дают дописать буфер, затем ``kill()`` + ограниченное ожидание. ``close``
    идемпотентен и возвращает код возврата.
    """

    def __init__(
        self,
        device: Optional[str] = None,
        latency_ms: Optional[int] = None,
        rate: int = _PCM_RATE,
        channels: int = _PCM_CHANNELS,
        sample_width: int = DEFAULT_SAMPLE_WIDTH,
        *,
        write_timeout: float = DEFAULT_WRITE_TIMEOUT,
    ) -> None:
        self.rate = int(rate)
        self.channels = int(channels)
        self.sample_width = int(sample_width)
        self._write_timeout = max(0.1, float(write_timeout))
        self.command = build_stream_command(
            device, latency_ms, self.rate, self.channels
        )
        self._closed = False
        self._broken = False
        self._returncode: Optional[int] = None
        self._stderr: _StderrTail
        try:
            self._process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PcmStreamError(f"pacat не запустился: {exc}") from exc
        stdin = getattr(self._process, "stdin", None)
        if stdin is None:  # pragma: no cover - защита от странного Popen
            self._kill_process()
            raise PcmStreamError("pacat запущен без stdin")
        self._stdin: Any = stdin
        # stderr читаем сразу: иначе 64 КБ трубы переполнятся и pacat встанет.
        self._stderr = _StderrTail(getattr(self._process, "stderr", None))
        self._stderr.start()

    def __enter__(self) -> "PcmWriter":
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False

    @property
    def closed(self) -> bool:
        """True после :meth:`close`."""
        return self._closed

    @property
    def returncode(self) -> Optional[int]:
        """Код возврата ``pacat`` (``None``, пока поток не закрыт)."""
        return self._returncode

    def _kill_process(self) -> None:
        """Немедленно убивает ``pacat`` (ожидание — забота вызывающего)."""
        try:
            self._process.kill()
        except Exception:  # noqa: BLE001 - процесс мог уже умереть
            pass

    def write(self, data: bytes, timeout: Optional[float] = None) -> None:
        """Пишет блок PCM в поток (блокирующе, с верхним пределом ожидания).

        Сама запись идёт в отдельной daemon-нити, чтобы основной поток мог
        выйти из ``write`` по таймауту. При таймауте поток считается
        оборванным: ``pacat`` убивается, а повторная запись запрещена — иначе
        два писателя перемешали бы PCM.

        ``timeout`` — разовый предел ожидания вместо ``write_timeout`` потока
        (нужен «прогреву»: там зависание надо замечать быстро).
        """
        if self._closed:
            raise PcmStreamError("PCM-поток уже закрыт")
        if self._broken:
            raise PcmStreamError("PCM-поток оборван после зависшей записи")
        if not data:
            return
        error: Dict[str, BaseException] = {}
        done = threading.Event()

        def worker() -> None:
            """Пишет блок и сбрасывает буфер Python (flush — часть записи)."""
            try:
                self._stdin.write(data)
                # Сбрасываем буфер Python: иначе короткий хвост фразы мог бы
                # задержаться до следующего блока и дать слышимую паузу.
                flush = getattr(self._stdin, "flush", None)
                if flush is not None:
                    flush()
            except (OSError, ValueError) as exc:
                error["exc"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=worker, name="pacat-write", daemon=True)
        thread.start()
        limit = self._write_timeout if timeout is None else max(0.1, float(timeout))
        if not done.wait(limit):
            self._broken = True
            log.warning(
                "PCM-поток: запись в pacat зависла (>%.0f с) — поток убит",
                limit,
            )
            self._kill_process()
            raise PcmStreamError(
                f"запись в pacat зависла (>{limit:.0f} с)"
            )
        if "exc" in error:
            self._broken = True
            raise PcmStreamError(
                f"запись в pacat не удалась: {error['exc']}"
            ) from error["exc"]

    def write_silence(
        self,
        ms: float,
        rate: Optional[int] = None,
        channels: Optional[int] = None,
        sample_width: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> None:
        """Пишет ``ms`` миллисекунд тишины (нули) в поток.

        Параметры по умолчанию — параметры самого потока: писать «чужую»
        тишину нельзя, иначе сдвиг каналов/частоты. ``timeout`` — разовый
        предел ожидания записи (см. :meth:`write`).
        """
        try:
            duration = max(0.0, float(ms))
        except (TypeError, ValueError):
            return
        if duration <= 0:
            return
        rate = self.rate if rate is None else int(rate)
        channels = self.channels if channels is None else int(channels)
        width = self.sample_width if sample_width is None else int(sample_width)
        frames = int(round(rate * duration / 1000.0))
        size = frames * channels * width
        if size > 0:
            self.write(bytes(size), timeout=timeout)

    def _call_bounded(
        self, action: Callable[[], Any], timeout: float
    ) -> bool:
        """Выполняет ``action`` в daemon-нити; ``False`` — не успела.

        Нужен только для ``stdin.close()``: на переполненной трубе он тоже
        может блокироваться, а зависший close не должен пережить объявление.
        """
        done = threading.Event()

        def runner() -> None:
            try:
                action()
            except Exception:  # noqa: BLE001 - закрытие не критично
                pass
            finally:
                done.set()

        threading.Thread(
            target=runner, name="pacat-close-stdin", daemon=True
        ).start()
        return done.wait(max(0.0, timeout))

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT) -> int:
        """Закрывает stdin и ждёт ``pacat``; возвращает код возврата.

        Общее ожидание ограничено ``timeout``: сначала даём процессу нормально
        завершиться (дренаж буфера PA), затем ``kill()`` и ещё не дольше
        :data:`DEFAULT_KILL_TIMEOUT`. Ненулевой код не бросается (звук уже не
        вернуть): только warning. Метод идемпотентен.
        """
        if self._closed:
            return self._returncode or 0
        self._closed = True
        timeout = max(0.0, float(timeout))
        self._call_bounded(self._stdin.close, timeout)

        # ``wait()`` нельзя звать напрямую: он может игнорировать timeout и
        # зависнуть навсегда. Ждём событие завершения в отдельной нити.
        done = threading.Event()
        result: Dict[str, Any] = {}

        def waiter() -> None:
            try:
                result["code"] = self._process.wait()
            except Exception as exc:  # noqa: BLE001 - ждать всё равно нужно
                result["error"] = exc
            finally:
                done.set()

        threading.Thread(target=waiter, name="pacat-wait", daemon=True).start()
        if not done.wait(timeout):
            log.warning(
                "PCM-поток: pacat не завершился за %.1f с — убиваем", timeout
            )
            self._kill_process()
            # После kill процесс обычно завершается сразу; ждём недолго.
            done.wait(min(DEFAULT_KILL_TIMEOUT, timeout))

        code: Optional[int]
        if "error" in result:
            log.warning("PCM-поток: pacat не дождался (%s)", result["error"])
            code = getattr(self._process, "returncode", None)
        elif "code" in result:
            code = result["code"]
        else:
            code = getattr(self._process, "returncode", None)
        if code is None:
            code = -9  # процесс не отдал код (завис даже после kill)
        self._returncode = int(code or 0)

        self._stderr.join(min(DEFAULT_KILL_TIMEOUT, timeout))
        if self._returncode:
            detail = self._stderr.tail() or str(self._returncode)
            log.warning(
                "PCM-поток: pacat завершился с ошибкой (%s) — хвост "
                "объявления мог потеряться",
                detail,
            )
        return self._returncode
