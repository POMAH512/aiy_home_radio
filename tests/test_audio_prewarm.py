"""Тесты «прогрева» звука перед первым объявлением после загрузки.

Холодный старт: первый поток ``pacat`` может встать сразу, и тогда
приветствие повторяется целиком. ``Tts.prewarm`` пишет тишину с коротким
таймаутом: зависание видно, а повтор ничего не озвучивает.
"""

from __future__ import annotations

from radio.audio.stream import PcmStreamError
from radio.config import AudioConfig
from radio.tts import TTS


class _Writer:
    """Заглушка PCM-потока: первые ``fail`` записей «зависают»."""

    def __init__(self, fail: int = 0) -> None:
        self.fail = fail
        self.writes: list = []
        self.closed = 0

    def write_silence(self, ms, **kwargs) -> None:
        self.writes.append((ms, kwargs.get("timeout")))
        if self.fail > 0:
            self.fail -= 1
            raise PcmStreamError("запись в pacat зависла (>2 с)")

    def close(self) -> None:
        self.closed += 1


def _engine(monkeypatch, tmp_path, writers):
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(engine, "open_writer", lambda: writers.pop(0))
    return engine


def test_prewarm_ok_first_try(monkeypatch, tmp_path) -> None:
    good = _Writer()
    engine = _engine(monkeypatch, tmp_path, [good])
    assert engine.prewarm(pause=0) is True
    assert good.writes and good.writes[0][1] is not None
    assert good.closed == 1


def test_prewarm_retries_after_stall(monkeypatch, tmp_path) -> None:
    bad = _Writer(fail=1)
    good = _Writer()
    engine = _engine(monkeypatch, tmp_path, [bad, good])
    assert engine.prewarm(pause=0) is True
    assert bad.closed == 1
    assert good.writes is not None


def test_prewarm_returns_false_when_never_ready(monkeypatch, tmp_path) -> None:
    writers = [_Writer(fail=1) for _ in range(4)]
    engine = _engine(monkeypatch, tmp_path, writers)
    assert engine.prewarm(tries=4, pause=0) is False
