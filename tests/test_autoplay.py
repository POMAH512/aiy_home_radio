"""Тесты автопродления «бесконечного радио» (Autoplay, без сети/MPD)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from radio.autoplay import Autoplay, is_user_paused, set_user_paused


class FakeMPD:
    def __init__(self) -> None:
        self.state = "stop"
        self.song = {}

    def status(self):
        return {"state": self.state}

    def current(self):
        return dict(self.song)


class FakeController:
    """Мини-контроллер: только то, что нужно Autoplay."""

    def __init__(self) -> None:
        self.mpd = FakeMPD()
        self.locals = []
        self.played_playlist = 0
        self.played_stations = []

    def queue_files(self):
        return list(self.locals)

    def play_playlist(self, name=None):
        self.played_playlist += 1

    def play_station(self, station_id=None):
        self.played_stations.append(station_id)


class StubFetcher:
    def __init__(self, files=None, request_present=False, request_empty=False):
        self.files = list(files or [])
        self.request_present = request_present
        self.request_empty = request_empty
        self.requests = []
        self.closed = 0

    def list_remote_media(self):
        return list(self.files)

    def remote_exists(self, name):
        return self.request_present

    def request_pending(self):
        # Пустой (0-байтный) request.txt считается уже «съеденным».
        return bool(self.request_present and not self.request_empty)

    def write_request(self, seed):
        self.requests.append(seed)

    def close(self):
        self.closed += 1


class FakeWave:
    def __init__(self, remaining=None, available=None, cursor=0):
        self._titles = list(remaining or [])
        self._cursor = int(cursor)
        self._available = list(available or [])
        self.pending = []

    def remaining(self):
        return list(self._titles[self._cursor:])

    def read(self):
        return ("sig", list(self._titles), self._cursor, None)

    def available(self):
        return list(self._available)

    def is_pending(self):
        return False

    def set_pending(self, value, ttl=None):
        self.pending.append(value)


def make_cfg(tmp_path, **overrides):
    ap = dict(
        enabled=True,
        list_target=3,
        poll_interval=30.0,
        server_refill_at=1,
        request_margin=1,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=1800.0,
        pending_seconds=300.0,
        wave_stall_seconds=120.0,
        request_stale_seconds=1800.0,
        fallback_enabled=True,
        fallback_station="europa-plus",
    )
    ap.update(overrides)
    return SimpleNamespace(
        paths=SimpleNamespace(
            data_dir=Path(tmp_path) / "data",
            music_dir=Path(tmp_path) / "music",
        ),
        youtubot=SimpleNamespace(request_filename="request.txt"),
        net=SimpleNamespace(),
        autoplay=SimpleNamespace(**ap),
    )


def _auto(cfg, wave, controller, fetcher, clock=None):
    return Autoplay(
        cfg,
        wave,
        controller,
        fetcher_factory=lambda: fetcher,
        clock=clock or (lambda: 1000.0),
    )


def _playing(controller, title="Kino", artist="Viktor", file="a.ogg"):
    controller.mpd.state = "play"
    controller.mpd.song = {"file": file, "Title": title, "Artist": artist}


# --- новый запрос-сид -----------------------------------------------------

def test_seed_when_server_empty_and_wave_exhausted(tmp_path) -> None:
    """Сид уходит, когда на сервере 0 незабранных и волна исчерпана."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=["only"])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Viktor Kino"]
    assert wave.pending == [True]  # поднят флаг «грузится волна»


def test_no_seed_when_server_has_untaken(tmp_path) -> None:
    """Пока на сервере есть незабранные аудио — новую волну не заказываем."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=["only"])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=["new.ogg"], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == []


def test_no_seed_while_playable_reserve_above_margin(tmp_path) -> None:
    """Резерв (очередь + играбельный хвост) больше margin — новую волну не просим."""
    cfg = make_cfg(tmp_path, request_margin=1)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []  # живая очередь пуста
    wave = FakeWave(remaining=["A", "B"], available=["A.ogg", "B.ogg"])
    fetcher = StubFetcher(files=[], request_present=False)
    auto = _auto(cfg, wave, ctrl, fetcher)

    auto._maybe_request()  # reserve = 0 + 2 = 2 > 1
    assert fetcher.requests == []

    wave._available = []  # файлы хвоста ушли → reserve = 0 <= margin
    auto._maybe_request()
    assert fetcher.requests == ["Viktor Kino"]


def test_request_fires_while_last_track_queued(tmp_path) -> None:
    """Реквест уходит, пока в живой очереди ещё есть трек (резерв == margin)."""
    cfg = make_cfg(tmp_path, request_margin=1)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = ["Now Playing.ogg"]  # один трек уже занимает очередь
    wave = FakeWave(remaining=[], available=[])
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Viktor Kino"]


def test_request_margin_two_requests_earlier(tmp_path) -> None:
    """margin=2 — заказываем ещё раньше: пока в резерве 2 играбельных трека."""
    cfg = make_cfg(tmp_path, request_margin=2)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=["A", "B"], available=["A.ogg", "B.ogg"])
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()  # reserve = 2 <= margin

    assert fetcher.requests == ["Viktor Kino"]


def test_no_seed_when_request_pending(tmp_path) -> None:
    """Висящий ``request.txt`` не дублируем."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=True)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == []


def test_seed_cooldown_honored(tmp_path) -> None:
    """Повторный запрос не уходит раньше cooldown/seed-cooldown."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()
    assert len(fetcher.requests) == 1

    auto._maybe_request()  # сразу — cooldown/pending не истекли
    assert len(fetcher.requests) == 1

    clock["t"] += 2000  # > cooldown и > seed_cooldown
    auto._maybe_request()
    assert len(fetcher.requests) == 2


def test_seed_persisted_in_state(tmp_path) -> None:
    """Сид помнится в ``autoplay_state.json`` (переживает перезапуск)."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl, title="Song", artist="Band")
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    data = json.loads((cfg.paths.data_dir / "autoplay_state.json").read_text(encoding="utf-8"))
    assert data["seed"] == "Band Song"
    assert "Band Song" in data["seeds"]


# --- fallback (без тишины) -----------------------------------------------

def test_fallback_plays_station_when_queue_empty(tmp_path) -> None:
    """Пустая очередь и ничего не играет → включаем fallback-станцию."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.state = "stop"
    ctrl.mpd.song = {}

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_fallback()

    assert ctrl.played_stations == ["europa-plus"]


def test_fallback_returns_to_list_when_locals_appear(tmp_path) -> None:
    """Локальные треки появились — возвращаемся к «Моему плейлисту»."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.song = {}
    auto = _auto(cfg, FakeWave(), ctrl, StubFetcher())

    auto._maybe_fallback()  # включили станцию
    assert ctrl.played_stations == ["europa-plus"]

    ctrl.locals = ["a.ogg"]
    ctrl.mpd.song = {"file": "http://stream"}
    auto._maybe_fallback()

    assert ctrl.played_playlist == 1


def test_fallback_disabled(tmp_path) -> None:
    """``fallback_enabled=false`` — станцию не включаем."""
    cfg = make_cfg(tmp_path, fallback_enabled=False)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.song = {}

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_fallback()

    assert ctrl.played_stations == []


def test_fallback_plays_even_with_user_paused(tmp_path) -> None:
    """fallback не гейтится `user_paused` (тишину не оставляем; rpi-поведение)."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.song = {}
    auto = _auto(cfg, FakeWave(), ctrl, StubFetcher())

    set_user_paused(cfg.paths.data_dir, True)
    auto._maybe_fallback()

    assert ctrl.played_stations == ["europa-plus"]


def test_seed_ignores_empty_request_txt(tmp_path) -> None:
    """Пустой (0-байтный) request.txt не блокирует новый запрос (уже съеден)."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl, title="Song", artist="Band")
    fetcher = StubFetcher(files=[], request_present=True, request_empty=True)
    auto = _auto(cfg, wave, ctrl, fetcher)

    auto._maybe_request()

    assert fetcher.requests == ["Band Song"]


def test_seed_blocked_by_nonempty_request_txt(tmp_path) -> None:
    """Активный (непустой) request.txt не дублируем."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=True, request_empty=False)
    auto = _auto(cfg, wave, ctrl, fetcher)

    auto._maybe_request()

    assert fetcher.requests == []


# --- протухший request.txt (сервер молчит) --------------------------------

class ConstantMtimeFetcher(StubFetcher):
    """Сервер «молчит»: время самого свежего файла канала не меняется."""

    def __init__(self, *args, mtime=100.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.mtime = mtime

    def channel_newest_mtime(self):
        return self.mtime


class GrowingMtimeFetcher(StubFetcher):
    """Сервер работает: каждый зонд видит более свежий файл."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mtime = 100.0

    def channel_newest_mtime(self):
        self.mtime += 1.0
        return self.mtime


def test_autoplay_requeues_when_request_stale(tmp_path) -> None:
    """Сервер молчит дольше окна — протухший request.txt перезаписываем сидом."""
    cfg = make_cfg(tmp_path, request_stale_seconds=1800.0)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = ConstantMtimeFetcher(files=[], request_present=True)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()  # первый зонд: запоминаем mtime, но не окно
    assert fetcher.requests == []

    clock["t"] += 1799  # ещё внутри окна
    auto._maybe_request()
    assert fetcher.requests == []

    clock["t"] += 2  # суммарно > request_stale_seconds
    auto._maybe_request()
    assert fetcher.requests == ["Viktor Kino"]


def test_autoplay_keeps_waiting_while_channel_progresses(tmp_path) -> None:
    """Файлы канала обновляются — запрос не протухает, даже если время идёт."""
    cfg = make_cfg(tmp_path, request_stale_seconds=1800.0)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = GrowingMtimeFetcher(files=[], request_present=True)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    for _ in range(5):
        auto._maybe_request()
        clock["t"] += 5000  # много больше окна между зондами

    assert fetcher.requests == []


def test_autoplay_request_stale_conservative_without_probe(tmp_path) -> None:
    """Без channel_newest_mtime нечем мерить прогресс — request не трогаем."""
    cfg = make_cfg(tmp_path, request_stale_seconds=1800.0)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=True)  # без зонда
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()
    clock["t"] += 99999
    auto._maybe_request()

    assert fetcher.requests == []


# --- user_paused ----------------------------------------------------------

def test_user_paused_blocks_resume(tmp_path) -> None:
    """Ручная пауза/стоп отключает автовозбуждение до ручного play."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = ["a.ogg"]
    ctrl.mpd.state = "stop"
    auto = _auto(cfg, FakeWave(), ctrl, StubFetcher())

    set_user_paused(cfg.paths.data_dir, True)
    auto._maybe_resume()
    assert ctrl.played_playlist == 0

    set_user_paused(cfg.paths.data_dir, False)
    auto._maybe_resume()
    assert ctrl.played_playlist == 1


def test_resume_when_queue_full_and_stopped(tmp_path) -> None:
    """Очередь не пуста, плеер стоит — возобновляем первый локальный."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = ["a.ogg"]
    ctrl.mpd.state = "stop"

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_resume()

    assert ctrl.played_playlist == 1


def test_tick_disabled_noop(tmp_path) -> None:
    """При ``autoplay.enabled=false`` такт ничего не делает."""
    cfg = make_cfg(tmp_path, enabled=False)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.song = {}
    _auto(cfg, FakeWave(), ctrl, StubFetcher()).tick()

    assert ctrl.played_stations == [] and ctrl.played_playlist == 0
