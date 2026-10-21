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
"""

from __future__ import annotations

import logging
import subprocess
from typing import Any, Optional

from .pacat import (
    _PCM_CHANNELS,
    _PCM_FORMAT,
    _PCM_RATE,
    _pulse_device,
    build_pacat_command,
    kill_pipeline_process,
    process_stderr,
)

log = logging.getLogger("radio.tts")

#: Ширина сэмпла формата ``s16le``, байт.
DEFAULT_SAMPLE_WIDTH = 2


class PcmStreamError(RuntimeError):
    """Поток ``pacat`` не открылся или оборвался при записи."""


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
    resolved = _pulse_device(device)
    if resolved != "default":
        command.append(f"--device={resolved}")
    return command


class PcmWriter:
    """Контекстный менеджер: ``pacat --playback`` с PCM в stdin.

    Один экземпляр = один sink-input на всё объявление. ``write`` блокирующий:
    когда буфер PulseAudio заполнен, ``pacat`` перестаёт читать stdin, и мы
    ждём — это и есть пейсинг без ``sleep``.

    ``device`` — sink из конфига (``@DEFAULT_SINK@``/``None`` → ``default``);
    ``latency_ms`` — ``audio.sample_latency_ms`` (на устройстве 200). Оба
    параметра НЕ меняются во время звука.
    """

    def __init__(
        self,
        device: Optional[str] = None,
        latency_ms: Optional[int] = None,
        rate: int = _PCM_RATE,
        channels: int = _PCM_CHANNELS,
        sample_width: int = DEFAULT_SAMPLE_WIDTH,
    ) -> None:
        self.rate = int(rate)
        self.channels = int(channels)
        self.sample_width = int(sample_width)
        self.command = build_stream_command(
            device, latency_ms, self.rate, self.channels
        )
        self._closed = False
        self._returncode: Optional[int] = None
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
            kill_pipeline_process(self._process)
            raise PcmStreamError("pacat запущен без stdin")
        self._stdin: Any = stdin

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

    def write(self, data: bytes) -> None:
        """Пишет блок PCM в поток (блокирующе, без собственных пауз)."""
        if self._closed:
            raise PcmStreamError("PCM-поток уже закрыт")
        if not data:
            return
        try:
            self._stdin.write(data)
            # Сбрасываем буфер Python: иначе короткий хвост фразы мог бы
            # задержаться до следующего блока и дать слышимую паузу.
            flush = getattr(self._stdin, "flush", None)
            if flush is not None:
                flush()
        except (OSError, ValueError) as exc:
            raise PcmStreamError(f"запись в pacat не удалась: {exc}") from exc

    def write_silence(
        self,
        ms: float,
        rate: Optional[int] = None,
        channels: Optional[int] = None,
        sample_width: Optional[int] = None,
    ) -> None:
        """Пишет ``ms`` миллисекунд тишины (нули) в поток.

        Параметры по умолчанию — параметры самого потока: писать «чужую»
        тишину нельзя, иначе сдвиг каналов/частоты.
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
            self.write(bytes(size))

    def close(self) -> int:
        """Закрывает stdin и ждёт ``pacat``; возвращает код возврата.

        Ненулевой код не бросается (звук уже не вернуть): только warning.
        Метод идемпотентен.
        """
        if self._closed:
            return self._returncode or 0
        self._closed = True
        try:
            self._stdin.close()
        except (OSError, ValueError):
            pass
        try:
            code = self._process.wait()
        except Exception as exc:  # noqa: BLE001 - ждать обязательно
            log.warning("PCM-поток: pacat не дождался (%s)", exc)
            kill_pipeline_process(self._process)
            code = getattr(self._process, "returncode", -1)
        self._returncode = int(code or 0)
        if self._returncode:
            detail = process_stderr(self._process) or str(self._returncode)
            log.warning(
                "PCM-поток: pacat завершился с ошибкой (%s) — хвост "
                "объявления мог потеряться",
                detail,
            )
        return self._returncode
