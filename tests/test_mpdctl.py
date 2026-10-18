"""Тесты MPDController: потокобезопасность и игра потока без стирания очереди."""

from __future__ import annotations

import sys
import threading
import time
import types

from radio.config import MPDConfig
from radio.mpdctl import MPDController


def _install_fake_mpd(monkeypatch, events):
    """Подменяет модуль ``mpd``: клиент пишет операции в общий журнал."""
    module = types.ModuleType("mpd")

    class ConnectionError(Exception):
        pass

    class CommandError(Exception):
        pass

    class MPDClient:
        def connect(self, host, port):
            pass

        def password(self, pw):
            pass

        def close(self):
            pass

        def _rec(self, name, *args):
            time.sleep(0.0005)  # расширяем окно гонки между потоками
            events.append((name, threading.get_ident(), args))

        def clear(self):
            self._rec("clear")

        def add(self, uri):
            self._rec("add", uri)

        def play(self, *args):
            self._rec("play", *args)

        def status(self):
            return {}

    module.MPDClient = MPDClient
    module.ConnectionError = ConnectionError
    module.CommandError = CommandError
    monkeypatch.setitem(sys.modules, "mpd", module)


class _State:
    """Состояние очереди для stateful-заглушки MPD."""

    def __init__(self):
        self.songs = []
        self.playing = None
        self.cleared = 0


def _install_stateful_mpd(monkeypatch):
    """Подменяет ``mpd`` клиентом, который реально ведёт очередь."""
    module = types.ModuleType("mpd")
    state = _State()

    class ConnectionError(Exception):
        pass

    class CommandError(Exception):
        pass

    class MPDClient:
        def connect(self, host, port):
            pass

        def password(self, pw):
            pass

        def close(self):
            pass

        def clear(self):
            state.cleared += 1
            state.songs = []
            state.playing = None

        def add(self, uri):
            state.songs.append(uri)

        def playlistinfo(self):
            return [{"file": f, "Pos": str(i)} for i, f in enumerate(state.songs)]

        def delete(self, pos):
            index = int(pos)
            del state.songs[index]
            if state.playing is not None:
                if index < state.playing:
                    state.playing -= 1
                elif index == state.playing:
                    state.playing = None

        def play(self, *args):
            if args:
                state.playing = int(args[0])

        def consume(self, value):
            pass

        def status(self):
            return {"song": state.playing}

    module.MPDClient = MPDClient
    module.ConnectionError = ConnectionError
    module.CommandError = CommandError
    monkeypatch.setitem(sys.modules, "mpd", module)
    return state


# --- потокобезопасность составных операций --------------------------------

def test_play_local_is_atomic_across_threads(monkeypatch) -> None:
    """clear→add→play одного потока не перемешивается с другим (RLock)."""
    events = []
    _install_fake_mpd(monkeypatch, events)
    ctrl = MPDController(MPDConfig())

    def worker():
        for _ in range(25):
            ctrl.play_local("a.ogg")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert all(not thread.is_alive() for thread in threads), "дедлок в MPDController"
    assert len(events) == 4 * 25 * 3
    for i in range(0, len(events), 3):
        chunk = events[i:i + 3]
        assert [c[0] for c in chunk] == ["clear", "add", "play"]
        assert len({c[1] for c in chunk}) == 1  # один и тот же поток


def test_reentrant_nested_calls_do_not_deadlock(monkeypatch) -> None:
    """Вложенные ``_call`` внутри ``locked`` не приводят к дедлоку."""
    events = []
    _install_fake_mpd(monkeypatch, events)
    ctrl = MPDController(MPDConfig())

    ctrl.load_queue(["a.ogg", "b.ogg"], play=True)

    assert [e[0] for e in events] == ["clear", "add", "add", "play"]


def test_locked_context_is_reentrant(monkeypatch) -> None:
    """Внешний ``locked()`` и вложенный ``_call`` берут один и тот же замок."""
    events = []
    _install_fake_mpd(monkeypatch, events)
    ctrl = MPDController(MPDConfig())

    with ctrl.locked():
        ctrl.play_local("x.ogg")
        ctrl.load_queue(["y.ogg"], play=False)

    assert [e[0] for e in events] == ["clear", "add", "play", "clear", "add"]


# --- станция не стирает локальную очередь ---------------------------------

def test_play_stream_keeps_local_queue(monkeypatch) -> None:
    """Поток дописывается и играет, локальные треки остаются (clear НЕ зовём)."""
    state = _install_stateful_mpd(monkeypatch)
    state.songs = ["a.ogg", "http://old", "b.ogg"]
    state.playing = 1
    ctrl = MPDController(MPDConfig())

    assert ctrl.play_stream("http://new") is True

    assert state.cleared == 0  # очередь не очищалась
    assert state.songs == ["a.ogg", "b.ogg", "http://new"]
    assert state.playing == 2  # играет именно новый поток


def test_play_stream_purges_only_streams(monkeypatch) -> None:
    """Прежние потоки уходят, локальные треки — нет."""
    state = _install_stateful_mpd(monkeypatch)
    state.songs = ["a.ogg", "http://old", "b.ogg", "https://old2"]
    ctrl = MPDController(MPDConfig())

    assert ctrl.purge_streams() == 2
    assert state.songs == ["a.ogg", "b.ogg"]
    assert state.cleared == 0
