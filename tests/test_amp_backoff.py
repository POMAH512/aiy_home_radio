"""Backoff и замок MPD для перезапуска PCM в ``radio.amp``."""

from __future__ import annotations

import logging
from contextlib import contextmanager

from radio import amp


class FakeResult:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode


class Runner:
    """``raspi-gpio``: уровни из очереди, дальше — 0 (усилитель не поднялся)."""

    def __init__(self, levels=None):
        self.levels = list(levels or [])
        self.commands = []

    def __call__(self, args):
        self.commands.append(list(args))
        if args[:2] == ["raspi-gpio", "get"]:
            level = self.levels.pop(0) if self.levels else 0
            return FakeResult(f"GPIO 16: level={level} fsel=1 func=OUTPUT\n")
        return FakeResult(returncode=0)


class Clock:
    """Управляемые monotonic-часы."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LockedMPD:
    """MPD-заглушка: запоминает, держится ли замок в момент stop/play."""

    def __init__(self):
        self.events = []
        self.holding = False
        self.stops = 0
        self.plays = 0

    @contextmanager
    def _lock(self):
        assert not self.holding, "повторный вход в замок"
        self.holding = True
        self.events.append("lock")
        try:
            yield
        finally:
            self.holding = False
            self.events.append("unlock")

    def locked(self, timeout=None):
        return self._lock()

    def status(self):
        return {"state": "play"}

    def current(self):
        return {"file": "track.ogg"}

    def stop(self):
        assert self.holding, "stop вне замка MPD"
        self.stops += 1
        self.events.append("stop")

    def play(self):
        assert self.holding, "play вне замка MPD"
        self.plays += 1
        self.events.append("play")


def _run(mpd, runner, clock, backoff, slept):
    return amp.ensure_amp_report(
        mpd=mpd,
        runner=runner,
        card_present=lambda: True,
        sleep=slept.append,
        backoff=backoff,
    )


def test_failed_cycles_are_spaced_by_exponential_backoff(caplog) -> None:
    clock = Clock()
    backoff = amp.AmpBackoff(clock=clock)
    runner = Runner()
    mpd = LockedMPD()
    slept = []

    with caplog.at_level(logging.WARNING):
        first = _run(mpd, runner, clock, backoff, slept)
        second = _run(mpd, runner, clock, backoff, slept)
        third = _run(mpd, runner, clock, backoff, slept)
        assert first.cycled and not first.ok
        assert not second.cycled and not third.cycled
        assert (mpd.stops, mpd.plays) == (1, 1)
        assert slept == [2]  # одна пауза STOP→PLAY на одну попытку
        assert backoff.failures == 1
        assert backoff.cooldown() == 30.0

        clock.advance(29.0)
        blocked = _run(mpd, runner, clock, backoff, slept)
        assert not blocked.cycled
        assert (mpd.stops, mpd.plays) == (1, 1)

        clock.advance(1.0)  # ровно 30 с — попытка разрешена
        retried = _run(mpd, runner, clock, backoff, slept)
        assert retried.cycled
        assert (mpd.stops, mpd.plays) == (2, 2)
        assert slept == [2, 2]
        assert backoff.failures == 2
        assert backoff.cooldown() == 60.0

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "перезапуска PCM" in record.getMessage()
    ]
    assert any("попытка 1" in message for message in warnings)
    assert any("попытка 2" in message for message in warnings)


def test_cycle_holds_mpd_lock_around_stop_sleep_play() -> None:
    clock = Clock()
    mpd = LockedMPD()

    report = _run(mpd, Runner(), clock, amp.AmpBackoff(clock=clock), [])

    assert report.cycled is True
    assert mpd.events == ["lock", "stop", "play", "unlock"]


def test_success_resets_failure_counter() -> None:
    clock = Clock()
    backoff = amp.AmpBackoff(clock=clock)
    mpd = LockedMPD()

    failed = _run(mpd, Runner(), clock, backoff, [])
    assert failed.cycled and not failed.ok
    assert backoff.failures == 1

    clock.advance(30.0)
    # Пин поднялся сразу после перезапуска PCM → успех и сброс счётчика.
    runner = Runner(levels=[0, 0, 1])
    success = _run(mpd, runner, clock, backoff, [])

    assert success.ok and success.cycled
    assert backoff.failures == 0
    assert backoff.allow() is True


def test_backoff_caps_at_ten_minutes() -> None:
    backoff = amp.AmpBackoff(clock=Clock())
    delays = [backoff.note_failure() for _ in range(6)]
    assert delays == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0]


def test_plain_ensure_amp_still_returns_bool() -> None:
    assert amp.ensure_amp(card_present=lambda: False) is False
