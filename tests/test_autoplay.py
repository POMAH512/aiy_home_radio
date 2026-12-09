"""Тесты автопродления «бесконечного радио» (Autoplay, без сети/MPD)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from radio.autoplay import Autoplay, set_user_paused
from radio.control import SOURCE_PLAYLIST, SOURCE_RADIO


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
        self.source = SOURCE_PLAYLIST
        self.station_id: Optional[str] = None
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
        self.known = []
        self.closed = 0

    def list_remote_media(self):
        return list(self.files)

    def remote_exists(self, name):
        return self.request_present

    def request_pending(self):
        # Пустой (0-байтный) request.txt считается уже «съеденным».
        return bool(self.request_present and not self.request_empty)

    def write_known(self, titles):
        self.known.append(list(titles))

    def write_request(self, seed):
        self.requests.append(seed)

    def close(self):
        self.closed += 1


class FakeWave:
    def __init__(self, remaining=None, available=None, cursor=0, sig="sig"):
        self._titles = list(remaining or [])
        self._cursor = int(cursor)
        self._available = list(available or [])
        self._sig = sig
        self.pending = []

    def remaining(self):
        return list(self._titles[self._cursor:])

    def read(self):
        return (self._sig, list(self._titles), self._cursor, None)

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
        cooldown_seconds=180.0,
        seed_cooldown_seconds=1800.0,
        pending_seconds=300.0,
        wave_stall_seconds=120.0,
        request_stale_seconds=1800.0,
        fallback_enabled=True,
        fallback_station="europa-plus",
    )
    ap.update(overrides)
    ap.setdefault("request_margin", 0)  # заказ по факту исчерпания хвоста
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
    """Сид уходит, когда на сервере 0 незабранных и хвост волны исчерпан."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])  # курсор в конце манифеста
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Viktor Kino"]
    assert wave.pending == [True]  # поднят флаг «грузится волна»


def test_seed_is_last_playlist_item(tmp_path) -> None:
    """Новая волна строится от ПОСЛЕДНЕГО пункта плейлиста, а не от текущего трека."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=["First", "Last"], cursor=2)  # курсор в конце
    ctrl = FakeController()
    _playing(ctrl)  # сейчас играет другой трек («Viktor Kino»)
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Last"]


def test_no_seed_when_server_has_untaken(tmp_path) -> None:
    """Пока на сервере есть незабранные аудио - новую волну не заказываем."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])  # хвост исчерпан, но сервер не пуст
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=["new.ogg"], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == []


def test_no_order_while_tail_not_exhausted(tmp_path) -> None:
    """Пока в хвосте есть пункты (2 играбельных), заказа НЕТ."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []  # очередь MPD тут ни при чём
    wave = FakeWave(remaining=["A", "B"], available=["A.ogg", "B.ogg"])
    fetcher = StubFetcher(files=[], request_present=False)
    auto = _auto(cfg, wave, ctrl, fetcher)

    auto._maybe_request()  # хвост = 2 пункта - не исчерпан
    assert fetcher.requests == []

    # Оба пункта забраны (курсор в конце) - хвост исчерпан, заказ уходит.
    wave._titles = []
    auto._maybe_request()
    assert fetcher.requests == ["Viktor Kino"]


def test_order_fires_when_tail_exhausted_despite_queue(tmp_path) -> None:
    """Очередь MPD не влияет: хвост исчерпан → заказ, даже если очередь полна."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = ["Now.ogg", "Next.ogg"]  # в очереди ещё играет материал
    wave = FakeWave(remaining=[])  # хвост исчерпан
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Viktor Kino"]


def test_no_order_when_playable_tail_has_two(tmp_path) -> None:
    """В хвосте 2 играбельных пункта (кулдауны истекли) → заказа НЕТ."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=["Now", "Next"], available=["Now.ogg", "Next.ogg"])
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == []


def test_no_order_while_unresolved_promise_remains(tmp_path) -> None:
    """Нерезолвимый пункт-«обещание» в хвосте → заказа НЕТ (контраст с margin=1)."""
    cfg = make_cfg(tmp_path, request_margin=1)  # старое правило заказало бы здесь
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=["Promise"], available=[])  # файла нигде нет
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == []


def test_request_margin_does_not_trigger_early(tmp_path) -> None:
    """``request_margin`` > 0 больше не заказывает раньше: решает исчерпание хвоста."""
    cfg = make_cfg(tmp_path, request_margin=2)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=["A", "B"], available=["A.ogg", "B.ogg"])
    fetcher = StubFetcher(files=[], request_present=False)
    auto = _auto(cfg, wave, ctrl, fetcher)

    auto._maybe_request()  # reserve = 2 <= margin 2, но хвост НЕ исчерпан
    assert fetcher.requests == []

    wave._titles = []  # хвост исчерпан
    auto._maybe_request()
    assert fetcher.requests == ["Viktor Kino"]


def test_request_margin_default_is_zero(tmp_path) -> None:
    """Дефолт ``request_margin`` = 0 (заказ по факту исчерпания хвоста)."""
    from radio.config import AutoplayConfig

    assert AutoplayConfig().request_margin == 0
    assert make_cfg(tmp_path).autoplay.request_margin == 0


def test_request_pushes_disk_known(tmp_path) -> None:
    """Перед запросом выкладывается снимок диска (режим A: known.txt = диск)."""
    cfg = make_cfg(tmp_path)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Kino - Gruppa Krovi.ogg").write_bytes(b"x")
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=[])
    fetcher = StubFetcher(files=[], request_present=False)

    _auto(cfg, wave, ctrl, fetcher)._maybe_request()

    assert fetcher.requests == ["Viktor Kino"]
    assert fetcher.known == [["#v2", "kino gruppa krovi"]]


def test_request_forced_when_untaken_stale(tmp_path) -> None:
    """Недоставляемый серверный файл висит > request_stale_seconds - заказываем всё равно."""
    cfg = make_cfg(tmp_path, request_stale_seconds=1800.0)
    ctrl = FakeController()
    _playing(ctrl)
    ctrl.locals = []
    wave = FakeWave(remaining=[])
    fetcher = StubFetcher(files=["stuck.ogg"], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()  # заметили застой, но (пока) ждём фетчер
    assert fetcher.requests == []

    clock["t"] += 1799
    auto._maybe_request()
    assert fetcher.requests == []

    clock["t"] += 2  # суммарно > request_stale_seconds
    auto._maybe_request()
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

    auto._maybe_request()  # сразу - cooldown/pending не истекли
    assert len(fetcher.requests) == 1

    clock["t"] += 2000  # > cooldown и > seed_cooldown
    auto._maybe_request()
    assert len(fetcher.requests) == 2


# --- окно ожидания снимается по факту наполнения хвоста --------------------

def test_pending_window_cleared_when_wave_fills_tail(tmp_path) -> None:
    """Волна наполнила хвост → окно ожидания снимается, следующий заказ не ждёт."""
    cfg = make_cfg(
        tmp_path,
        pending_seconds=300.0,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=0.0,
    )
    ctrl = FakeController()
    _playing(ctrl)
    wave = FakeWave(remaining=[], available=[])  # хвост пуст
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()  # первый заказ: хвост пуст
    assert len(fetcher.requests) == 1
    assert auto._pending_until == 1300.0  # окно выставлено (now + pending_seconds)

    # Волна приехала и наполнила хвост (2 играбельных пункта) - окно снимаем.
    wave._titles = ["A", "B"]
    wave._available = ["A.ogg", "B.ogg"]
    clock["t"] += 50
    auto._maybe_request()
    assert auto._pending_until == 0.0  # окно сброшено по факту наполнения
    assert len(fetcher.requests) == 1  # хвост ещё не исчерпан - заказ не нужен

    # Хвост снова исчерпан, кулдаун прошёл → заказ уходит, окно не мешает.
    wave._titles = []
    wave._available = []
    clock["t"] += 200  # > cooldown_seconds
    auto._maybe_request()
    assert len(fetcher.requests) == 2


def test_pending_window_kept_while_server_silent(tmp_path) -> None:
    """Сервер молчит, хвост пуст → окно держится, повтора до pending_seconds нет."""
    cfg = make_cfg(
        tmp_path,
        pending_seconds=300.0,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=0.0,
    )
    ctrl = FakeController()
    _playing(ctrl)
    wave = FakeWave(remaining=[], available=[])  # хвост так и не наполнился
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()
    assert len(fetcher.requests) == 1
    assert auto._pending_until == 1300.0

    clock["t"] += 250  # 1250: кулдаун прошёл, но окно ещё нет
    auto._maybe_request()
    assert auto._pending_until == 1300.0  # окно НЕ сброшено
    assert len(fetcher.requests) == 1

    clock["t"] += 100  # 1350: окно истекло
    auto._maybe_request()
    assert len(fetcher.requests) == 2


def test_pending_window_not_cleared_by_promise_only(tmp_path) -> None:
    """Волна принесла только нерезолвимое «обещание» - окно НЕ снимаем."""
    cfg = make_cfg(
        tmp_path,
        pending_seconds=300.0,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=0.0,
    )
    ctrl = FakeController()
    _playing(ctrl)
    wave = FakeWave(remaining=[])
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()
    assert len(fetcher.requests) == 1

    wave._titles = ["Promise"]  # нерезолвимый пункт - играбельных нет
    clock["t"] += 50
    auto._maybe_request()
    assert auto._pending_until == 1300.0  # окно держится, волна не наполнила хвост
    assert len(fetcher.requests) == 1


def test_pending_window_cleared_when_sig_changes(tmp_path) -> None:
    """Смена sig (сервер ответил) снимает окно даже при пустом playable-хвосте."""
    cfg = make_cfg(
        tmp_path,
        pending_seconds=300.0,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=0.0,
    )
    ctrl = FakeController()
    _playing(ctrl)
    wave = FakeWave(remaining=[], sig="S1")
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()  # заказ при исчерпанном хвосте
    assert len(fetcher.requests) == 1
    assert auto._pending_until == 1300.0
    assert auto._request_sig == "S1"

    # Сервер ответил: sig S1 -> S2, но playable-хвост пуст (топ-ап уже разобрал).
    wave._sig = "S2"
    clock["t"] += 50  # кулдаун 180 ещё не прошёл
    auto._maybe_request()
    assert auto._pending_until == 0.0  # окно снято по смене sig

    clock["t"] += 200  # кулдаун истёк, хвост исчерпан
    auto._maybe_request()
    assert len(fetcher.requests) == 2


def test_pending_window_kept_when_sig_unchanged(tmp_path) -> None:
    """sig не менялся, сервер молчит → окно сохраняется, повтора нет."""
    cfg = make_cfg(
        tmp_path,
        pending_seconds=300.0,
        cooldown_seconds=180.0,
        seed_cooldown_seconds=0.0,
    )
    ctrl = FakeController()
    _playing(ctrl)
    wave = FakeWave(remaining=[], sig="S1")
    fetcher = StubFetcher(files=[], request_present=False)
    clock = {"t": 1000.0}
    auto = _auto(cfg, wave, ctrl, fetcher, clock=lambda: clock["t"])

    auto._maybe_request()
    assert len(fetcher.requests) == 1
    assert auto._pending_until == 1300.0

    clock["t"] += 250  # 1250: кулдаун прошёл, но окно ещё нет
    auto._maybe_request()
    assert auto._pending_until == 1300.0  # окно НЕ сброшено (sig не менялся)
    assert len(fetcher.requests) == 1

    clock["t"] += 100  # 1350: окно истекло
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
    """Локальные треки появились - возвращаемся к «Моему плейлисту»."""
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
    """``fallback_enabled=false`` - станцию не включаем."""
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
    """Сервер молчит дольше окна - протухший request.txt перезаписываем сидом."""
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
    """Файлы канала обновляются - запрос не протухает, даже если время идёт."""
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
    """Без channel_newest_mtime нечем мерить прогресс - request не трогаем."""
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
    """Очередь не пуста, плеер стоит - возобновляем первый локальный."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.locals = ["a.ogg"]
    ctrl.mpd.state = "stop"

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_resume()

    assert ctrl.played_playlist == 1


def test_resume_radio_reconnects_station_not_playlist(tmp_path) -> None:
    """Мёртвое радио: переподключаем ту же станцию, плейлист не трогаем."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.source = SOURCE_RADIO
    ctrl.station_id = "europa-plus"
    ctrl.locals = ["a.ogg"]  # очередь не пуста, но это не повод уходить в список
    ctrl.mpd.state = "stop"

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_resume()

    assert ctrl.played_stations == ["europa-plus"]
    assert ctrl.played_playlist == 0


def test_resume_radio_without_station_id_uses_default(tmp_path) -> None:
    """Без сохранённого id play_station() сам выберет текущую/первую станцию."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.source = SOURCE_RADIO
    ctrl.station_id = None
    ctrl.mpd.state = "stop"

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_resume()

    assert ctrl.played_stations == [None]
    assert ctrl.played_playlist == 0


def test_resume_playlist_keeps_playlist(tmp_path) -> None:
    """Мёртвый плейлист с непустой очередью - прежнее возобновление списка."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.locals = ["a.ogg"]
    ctrl.mpd.state = "stop"

    _auto(cfg, FakeWave(), ctrl, StubFetcher())._maybe_resume()

    assert ctrl.played_playlist == 1
    assert ctrl.played_stations == []


def test_note_manual_source_disables_fallback_return(tmp_path) -> None:
    """Ручной выбор источника снимает fallback: список сам не возвращается."""
    cfg = make_cfg(tmp_path)
    ctrl = FakeController()
    auto = _auto(cfg, FakeWave(), ctrl, StubFetcher())

    auto._fallback_active = True
    auto.note_manual_source()
    assert auto._fallback_active is False
    data = json.loads(
        (cfg.paths.data_dir / "autoplay_state.json").read_text(encoding="utf-8")
    )
    assert data["fallback_active"] is False

    ctrl.locals = ["a.ogg"]
    ctrl.mpd.state = "play"
    ctrl.mpd.song = {"file": "http://stream.example/radio"}
    auto._maybe_fallback()

    assert ctrl.played_playlist == 0


def test_tick_disabled_noop(tmp_path) -> None:
    """При ``autoplay.enabled=false`` такт ничего не делает."""
    cfg = make_cfg(tmp_path, enabled=False)
    ctrl = FakeController()
    ctrl.locals = []
    ctrl.mpd.song = {}
    _auto(cfg, FakeWave(), ctrl, StubFetcher()).tick()

    assert ctrl.played_stations == [] and ctrl.played_playlist == 0


def test_tick_reuses_passed_fetcher(tmp_path) -> None:
    """Готовый фетчер такта: второго SSH нет, чужую сессию не закрываем."""
    cfg = make_cfg(tmp_path)
    wave = FakeWave(remaining=[])
    ctrl = FakeController()
    _playing(ctrl)
    fetcher = StubFetcher(files=[], request_present=False)
    created = []

    def factory():
        created.append(1)
        raise AssertionError("второй фетчер не нужен")

    auto = Autoplay(cfg, wave, ctrl, fetcher_factory=factory, clock=lambda: 1000.0)
    auto.tick(fetcher)

    assert created == []
    assert fetcher.requests == ["Viktor Kino"]
    assert fetcher.closed == 0
