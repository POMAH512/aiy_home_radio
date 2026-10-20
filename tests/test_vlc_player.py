"""Тесты VLC-обёртки: фейковый ``vlc`` в ``sys.modules`` (libvlc не нужен)."""

from __future__ import annotations

import importlib
import sys
import time
from types import SimpleNamespace

import pytest

_END = "MediaPlayerEndReached"
_ERROR = "MediaPlayerEncounteredError"


class FakeEventManager:
    """Запоминает обработчики по типу события и умеет их «выстреливать»."""

    def __init__(self) -> None:
        self.handlers = {}

    def event_attach(self, event_type, callback) -> None:
        self.handlers[event_type] = callback

    def event_detach(self, event_type) -> None:
        self.handlers.pop(event_type, None)

    def fire(self, event_type) -> None:
        callback = self.handlers.get(event_type)
        if callback is not None:
            callback(None)


class FakePlayer:
    """media player libvlc: пишет громкость/stop, поведение задаёт тест."""

    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.volumes = []
        self.media = None
        self.events = FakeEventManager()
        self.stopped = 0
        self.played = 0
        self.released = False

    def set_media(self, media) -> None:
        self.media = media

    def audio_set_volume(self, volume) -> None:
        self.volumes.append(volume)

    def event_manager(self):
        return self.events

    def play(self) -> None:
        self.played += 1
        self.behavior(self)

    def stop(self) -> None:
        self.stopped += 1

    def release(self) -> None:
        self.released = True

    def get_length(self) -> int:
        return 1000


class FakeInstance:
    def __init__(self, player: FakePlayer) -> None:
        self.player = player
        self.media_paths = []
        self.released = False

    def media_player_new(self):
        return self.player

    def media_new(self, path):
        self.media_paths.append(path)
        return SimpleNamespace(path=path)

    def release(self) -> None:
        self.released = True


class FakeVlcModule:
    """Минимальная замена ``python-vlc`` для ``radio.vlc_player``."""

    EventType = SimpleNamespace(
        MediaPlayerEndReached=_END,
        MediaPlayerEncounteredError=_ERROR,
    )

    def __init__(self, behavior=None) -> None:
        self.behavior = behavior or (lambda player: None)
        self.args = None
        self.player = None
        self.instance = None

    def Instance(self, *args):
        self.args = args
        self.player = FakePlayer(self.behavior)
        self.instance = FakeInstance(self.player)
        return self.instance


def _load(monkeypatch, fake):
    """Перезагружает ``radio.vlc_player`` с подменённым ``sys.modules['vlc']``."""
    import radio.vlc_player as module

    monkeypatch.setitem(sys.modules, "vlc", fake)
    return importlib.reload(module)


# --- доступность ---------------------------------------------------------

def test_without_libvlc_unavailable_and_play_false(monkeypatch) -> None:
    """Нет libvlc — модуль импортируется, ``available()`` False, play → False."""
    module = _load(monkeypatch, None)

    player = module.VlcSamplePlayer()

    assert player.available() is False
    assert player.error
    assert player.play("sample.mp3") is False


def test_instance_created_with_pulse_args(monkeypatch) -> None:
    """Инстанс создаётся с --no-video/--aout=pulse/--quiet и плеером."""
    fake = FakeVlcModule()
    module = _load(monkeypatch, fake)

    player = module.VlcSamplePlayer()

    assert player.available() is True
    assert fake.args == ("--no-video", "--aout=pulse", "--quiet")
    assert fake.instance.player is not None


# --- события libvlc ------------------------------------------------------

def test_end_reached_returns_true_and_sets_volume(monkeypatch) -> None:
    """EndReached → True; громкость уходит в audio_set_volume."""
    fake = FakeVlcModule(lambda player: player.events.fire(_END))
    module = _load(monkeypatch, fake)
    player = module.VlcSamplePlayer()

    result = player.play("sample.mp3", volume=40, timeout=5.0)

    assert result is True
    assert fake.player.volumes == [40]
    assert fake.instance.media_paths == ["sample.mp3"]
    assert fake.player.stopped == 0
    assert fake.player.events.handlers == {}  # обработчики сняты


def test_encountered_error_stops_and_returns_false(monkeypatch) -> None:
    """EncounteredError → stop() и False."""
    fake = FakeVlcModule(lambda player: player.events.fire(_ERROR))
    module = _load(monkeypatch, fake)
    player = module.VlcSamplePlayer()

    result = player.play("sample.mp3", timeout=5.0)

    assert result is False
    assert fake.player.stopped == 1


def test_timeout_stops_and_returns_false(monkeypatch) -> None:
    """Нет события конца → таймаут, stop() вызван, False (не висим)."""
    fake = FakeVlcModule()  # событие не приходит вовсе
    module = _load(monkeypatch, fake)
    player = module.VlcSamplePlayer()

    started = time.monotonic()
    result = player.play("sample.mp3", timeout=0.05)
    elapsed = time.monotonic() - started

    assert result is False
    assert fake.player.stopped == 1
    assert elapsed < 2.0


def test_close_releases_libvlc(monkeypatch) -> None:
    """``close()`` останавливает плеер и освобождает player/instance."""
    fake = FakeVlcModule()
    module = _load(monkeypatch, fake)
    player = module.VlcSamplePlayer()

    player.close()

    assert player.available() is False
    assert fake.player.stopped == 1
    assert fake.player.released is True
    assert fake.instance.released is True


def test_default_timeout_is_used(monkeypatch) -> None:
    """Сигнатура по умолчанию: ``timeout=10.0`` (событие приходит сразу)."""
    fake = FakeVlcModule(lambda player: player.events.fire(_END))
    module = _load(monkeypatch, fake)
    player = module.VlcSamplePlayer()

    assert player.play("sample.mp3") is True
    assert fake.player.played == 1
