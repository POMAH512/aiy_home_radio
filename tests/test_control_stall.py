"""Тесты против «зависания» управления: атомарный skip, короткий замок MPD, busy."""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path

import pytest

from radio import webapp as webapp_mod
from radio.config import Config, MPDConfig, PathsConfig
from radio.control import SOURCE_PLAYLIST, RadioController
from radio.mpdctl import MPDBusyError, MPDController

# --- 1. _skip_playlist атомарен (одна секция locked) ---------------------

class LockLogMPD:
    """Заглушка: пишет порядок вызовов, включая вход/выход из ``locked``."""

    def __init__(self, files, playing):
        self._queue = list(files)
        self.playing = playing
        self.log = []

    @contextlib.contextmanager
    def locked(self, timeout=None):
        self.log.append("enter")
        try:
            yield
        finally:
            self.log.append("exit")

    def current(self):
        self.log.append("current")
        return {"file": self.playing} if self.playing else {}

    def status(self):
        return {"state": "play"}

    def queue(self):
        # Тихо: тест сверяет точный лог вызовов (queue не входит в него).
        return [
            {"file": f, "pos": i, "title": "", "artist": ""}
            for i, f in enumerate(self._queue)
        ]

    def next(self):
        self.log.append("next")
        i = self._queue.index(self.playing)
        if i + 1 < len(self._queue):
            self.playing = self._queue[i + 1]

    def delete_file(self, name):
        self.log.append("delete_file")
        base = Path(name).name
        self._queue = [f for f in self._queue if Path(f).name != base]
        return True


def test_skip_playlist_is_atomic(tmp_path) -> None:
    """current → next → current → delete_file - внутри ОДНОЙ секции ``locked``."""
    ctrl = RadioController(Config())
    ctrl.mpd = LockLogMPD(["a.ogg", "b.ogg", "c.ogg"], "a.ogg")
    ctrl.source = SOURCE_PLAYLIST

    ctrl.next()

    assert ctrl.mpd.log == [
        "current",  # sync_source до входа в замок: сверяем флаг с фактом MPD
        "enter", "current", "next", "current", "delete_file", "exit",
    ]
    assert ctrl.mpd.playing == "b.ogg"
    assert [Path(f).name for f in ctrl.mpd._queue] == ["b.ogg", "c.ogg"]


# --- 2. add_local: update/wait_update - БЕЗ удержания замка ---------------

class AddFailMPD:
    """Первая ``add`` падает (база устарела); пишем глубину замка у update/wait."""

    def __init__(self) -> None:
        self._queue = []
        self._depth = 0
        self.log = []
        self.add_calls = 0

    @contextlib.contextmanager
    def locked(self, timeout=None):
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1

    def queue(self):
        return [{"file": f, "pos": i} for i, f in enumerate(self._queue)]

    def add(self, name):
        self.add_calls += 1
        if self.add_calls == 1:
            raise RuntimeError("MPD DB stale")
        self._queue.append(Path(name).name)

    def update(self, path=""):
        self.log.append(("update", self._depth))

    def wait_update(self, timeout=10.0):
        self.log.append(("wait_update", self._depth))


def test_add_local_updates_db_outside_lock(tmp_path) -> None:
    """Долгая переиндексация MPD выполняется вне замка (не стопорит next/pause)."""
    ctrl = RadioController(Config())
    mpd = AddFailMPD()
    ctrl.mpd = mpd

    assert ctrl.add_local("x.ogg") is True

    assert mpd.log == [("update", 0), ("wait_update", 0)]  # глубина замка 0
    assert mpd.add_calls == 2  # 1-я попытка (в замке) провалилась, 2-я - успех
    assert mpd._queue == ["x.ogg"]


def test_add_local_no_db_update_when_add_ok(tmp_path) -> None:
    """Если ``add`` прошёл сразу - база MPD не обновляется."""

    class OkMPD(AddFailMPD):
        def add(self, name):
            self.add_calls += 1
            self._queue.append(Path(name).name)

    ctrl = RadioController(Config())
    mpd = OkMPD()
    ctrl.mpd = mpd

    assert ctrl.add_local("y.ogg") is True
    assert mpd.log == []
    assert mpd._queue == ["y.ogg"]


# --- 3. ограниченный захват замка ----------------------------------------

def test_locked_timeout_raises_busy() -> None:
    """Занятый замок: ``locked(timeout=...)`` не висит, а поднимает ``MPDBusyError``."""
    ctrl = MPDController(MPDConfig())
    release = threading.Event()
    held = threading.Event()

    def hold():
        ctrl._lock.acquire()
        held.set()
        release.wait(timeout=5)
        ctrl._lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(timeout=2)
        with pytest.raises(MPDBusyError):
            with ctrl.locked(timeout=0.05):
                pass
    finally:
        release.set()
        thread.join(timeout=5)


def test_locked_timeout_ok_when_free() -> None:
    """Свободный замок: секция выполняется нормально."""
    ctrl = MPDController(MPDConfig())
    ran = []
    with ctrl.locked(timeout=0.5):
        ran.append(True)
    assert ran == [True]


# --- 4. endpoint отдаёт «занято» (503), а не виснет ----------------------

def _app(tmp_path):
    cfg = Config()
    cfg.paths = PathsConfig(
        root=Path(tmp_path),
        data_dir=Path(tmp_path) / "data",
        music_dir=Path(tmp_path) / "library",
        voice_cache_dir=Path(tmp_path) / "vc",
        sounds_dir=Path(tmp_path) / "sounds",
        holiday_file=Path(tmp_path) / "holidays.txt",
        birthday_file=Path(tmp_path) / "birthdays.txt",
        schedule_file=Path(tmp_path) / "schedule.txt",
        log_dir=Path(tmp_path) / "logs",
    )
    cfg.autoplay.enabled = False
    return webapp_mod.create_app(cfg)


def test_next_endpoint_busy_returns_503(tmp_path, monkeypatch) -> None:
    """Долгий захват замка → /api/next отвечает 503 «занято», не блокируется."""
    monkeypatch.setattr(webapp_mod, "CONTROL_LOCK_TIMEOUT", 0.05)
    app = _app(tmp_path)
    controller = app.extensions["radio"]

    release = threading.Event()
    held = threading.Event()

    def hold():
        controller.mpd._lock.acquire()  # имитируем долгий фоновый такт
        held.set()
        release.wait(timeout=5)
        controller.mpd._lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(timeout=2)
        resp = app.test_client().post("/api/next")
    finally:
        release.set()
        thread.join(timeout=5)

    assert resp.status_code == 503
    body = resp.get_json()
    assert body["ok"] is False
    assert "занят" in body["error"]


def test_prev_endpoint_busy_returns_503(tmp_path, monkeypatch) -> None:
    """Долгий захват замка → /api/prev отвечает 503 «занято», не блокируется."""
    monkeypatch.setattr(webapp_mod, "CONTROL_LOCK_TIMEOUT", 0.05)
    app = _app(tmp_path)
    controller = app.extensions["radio"]

    release = threading.Event()
    held = threading.Event()

    def hold():
        controller.mpd._lock.acquire()  # имитируем долгий фоновый такт
        held.set()
        release.wait(timeout=5)
        controller.mpd._lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(timeout=2)
        resp = app.test_client().post("/api/prev")
    finally:
        release.set()
        thread.join(timeout=5)

    assert resp.status_code == 503
    body = resp.get_json()
    assert body["ok"] is False
    assert "занят" in body["error"]
