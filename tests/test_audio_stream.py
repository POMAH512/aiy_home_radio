"""Тесты единого PCM-потока ``pacat`` (без звука и PulseAudio)."""

from __future__ import annotations

import logging

import pytest

from radio.audio import stream as stream_module
from radio.audio.stream import PcmWriter, build_stream_command


class _Stdin:
    """Заглушка stdin процесса: копит байты."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False
        self.flushes = 0

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    def flush(self) -> None:
        self.flushes += 1

    def close(self) -> None:
        self.closed = True


class _Reader:
    def __init__(self, text: bytes = b"") -> None:
        self.text = text

    def read(self):
        return self.text


class _PacatProc:
    """Заглушка процесса pacat."""

    def __init__(self, code: int = 0) -> None:
        self.stdin = _Stdin()
        self.stdout = None
        self.stderr = _Reader(b"boom" if code else b"")
        self.returncode = None
        self._code = code
        self.waited = False
        self.killed = False

    def wait(self, timeout=None):
        self.waited = True
        self.returncode = self._code
        return self._code

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _patch_popen(monkeypatch, process):
    commands = []

    def popen(command, **kwargs):
        commands.append((list(command), kwargs))
        return process

    monkeypatch.setattr(stream_module.subprocess, "Popen", popen)
    return commands


def test_build_stream_command_one_format_device_and_latency() -> None:
    """Формат/частота/каналы заданы один раз; sink и латентность — прежние."""
    command = build_stream_command("@DEFAULT_SINK@", 200)

    assert command[0] == "pacat"
    assert "--playback" in command
    assert command.count("--format=s16le") == 1
    assert command.count("--rate=48000") == 1
    assert command.count("--channels=2") == 1
    # @DEFAULT_SINK@ → флаг не передаём: pacat не понимает "default".
    assert not any(part.startswith("--device=") for part in command)
    assert command[command.index("--latency-msec") + 1] == "200"


def test_writer_writes_pcm_and_silence_then_closes(monkeypatch) -> None:
    """write пишет байты, write_silence — нули нужной длины, close ждёт."""
    process = _PacatProc()
    commands = _patch_popen(monkeypatch, process)

    writer = PcmWriter(device="alsa_output.test", latency_ms=200)
    writer.write(b"ab")
    # 10 мс при 48000 Гц, 2 канала, s16le = 480 * 2 * 2 = 1920 байт.
    writer.write_silence(10.0)
    assert writer.close() == 0

    assert bytes(process.stdin.data) == b"ab" + bytes(1920)
    assert process.stdin.closed and process.waited
    assert writer.closed
    assert "--device=alsa_output.test" in commands[0][0]


def test_writer_silence_zero_writes_nothing(monkeypatch) -> None:
    """Нулевая пауза не пишет ни байта (gap_ms=0 — обычный случай)."""
    process = _PacatProc()
    _patch_popen(monkeypatch, process)

    writer = PcmWriter()
    writer.write_silence(0)
    writer.close()

    assert bytes(process.stdin.data) == b""


def test_writer_close_nonzero_is_warning_not_exception(
    monkeypatch, caplog
) -> None:
    """Ненулевой код pacat не бросается, а логируется."""
    process = _PacatProc(code=1)
    _patch_popen(monkeypatch, process)
    writer = PcmWriter()

    with caplog.at_level(logging.WARNING):
        assert writer.close() == 1

    assert any("pacat завершился с ошибкой" in r.getMessage() for r in caplog.records)


def test_writer_popen_failure_raises_stream_error(monkeypatch) -> None:
    """Если pacat не стартовал — PcmStreamError (вызывающий уйдёт в фолбэк)."""

    def popen(command, **kwargs):
        raise FileNotFoundError("pacat")

    monkeypatch.setattr(stream_module.subprocess, "Popen", popen)

    with pytest.raises(stream_module.PcmStreamError):
        PcmWriter()
