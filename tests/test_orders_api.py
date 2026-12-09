"""Тесты API «Мой плейлист»: защита текущего/последнего трека буфера."""

from __future__ import annotations

import contextlib
from pathlib import Path

from radio import order as order_module
from radio import webapp as webapp_mod
from radio.config import Config, PathsConfig
from radio.control import SOURCE_PLAYLIST


class FakeMPD:
    """Мини-MPD: очередь + currentsong. ``song`` всегда ``-1`` (пауза/стоп)."""

    def __init__(self, queue=None, playing=""):
        self._queue = list(queue or [])
        self._playing = playing
        self.consumed = []

    def locked(self, timeout=None):
        return contextlib.nullcontext()

    def status(self):
        # Симулируем проблемное состояние отчёта: индекс текущего трека неизвестен.
        return {"state": "pause", "song": -1, "volume": "40"}

    def current(self):
        return {"file": self._playing} if self._playing else {}

    def queue(self):
        return [{"file": name, "pos": i} for i, name in enumerate(self._queue)]

    def delete_pos(self, pos):
        del self._queue[pos]

    def add(self, path):
        self._queue.append(Path(path).name)

    def move(self, from_pos, to_pos):
        item = self._queue.pop(from_pos)
        self._queue.insert(to_pos, item)

    def play_pos(self, pos):
        self._playing = self._queue[pos]

    def update(self, path=""):
        pass

    def wait_update(self, timeout=10.0):
        pass

    def consume(self, enabled):
        self.consumed.append(bool(enabled))

    def purge_streams(self):
        return 0

    def play(self):
        pass

    def pause(self):
        pass

    def stop(self):
        pass

    def next(self):
        pass

    def set_volume(self, value):
        return value

    def volume(self):
        return 40


class StubFetcher:
    """Заглушка YtFetcher: без SFTP, запоминает заказ/known и «request.txt»."""

    def __init__(self, remote_pending: bool = False) -> None:
        self.remote_pending = remote_pending
        self.requests = []
        self.written_known = []
        self.closed = 0

    def request_pending(self) -> bool:
        return self.remote_pending

    def request(self, query, known_titles=None) -> None:
        self.requests.append((query, list(known_titles or [])))

    def write_known(self, names) -> None:
        self.written_known.append(list(names))

    def close(self) -> None:
        self.closed += 1


def _patch_fetcher(monkeypatch, remote_pending: bool = False) -> StubFetcher:
    stub = StubFetcher(remote_pending=remote_pending)
    monkeypatch.setattr(webapp_mod, "YtFetcher", lambda *a, **k: stub)
    return stub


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
    cfg.autoplay.enabled = False  # без фонового потока в тестах
    app = webapp_mod.create_app(cfg)
    return app, app.extensions["radio"]


def _local_items(payload):
    return {
        item["id"]: item
        for item in payload["items"]
        if not str(item["id"]).startswith("wave:")
    }


# --- removable-флаг -------------------------------------------------------

def test_removable_flag_paused_song_minus_one(tmp_path) -> None:
    """Текущий (по currentsong) не съёмный, остальные - съёмные, при song == -1."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    payload = app.test_client().get("/api/orders").get_json()
    items = _local_items(payload)

    assert items["A.ogg"]["removable"] is False  # текущий/загруженный
    assert items["B.ogg"]["removable"] is True


def test_removable_flag_single_local_not_removable(tmp_path) -> None:
    """Единственный локальный трек - не съёмный (буфер не должен опустеть)."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["only.ogg"], playing="only.ogg")

    payload = app.test_client().get("/api/orders").get_json()
    items = _local_items(payload)

    assert items["only.ogg"]["removable"] is False


# --- удаление -------------------------------------------------------------

def test_remove_current_track_blocked(tmp_path) -> None:
    """Текущий трек убрать нельзя (даже при song == -1)."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    resp = app.test_client().post("/api/orders/remove", json={"items": ["A.ogg"]})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Играет сейчас - убрать нельзя"
    assert controller.mpd._queue == ["A.ogg", "B.ogg"]


def test_remove_non_current_track_allowed(tmp_path) -> None:
    """Не текущий трек (замена есть) убирается; текущий остаётся."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    resp = app.test_client().post("/api/orders/remove", json={"items": ["B.ogg"]})

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["removed"] == 1
    assert controller.mpd._queue == ["A.ogg"]


def test_remove_last_local_blocked(tmp_path) -> None:
    """Единственный локальный трек не убираем - иначе буфер опустеет."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["only.ogg"], playing="")

    resp = app.test_client().post("/api/orders/remove", json={"items": ["only.ogg"]})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Нельзя убрать последний трек буфера"
    assert controller.mpd._queue == ["only.ogg"]


def test_remove_all_locals_keeps_one(tmp_path) -> None:
    """Попытка убрать все локальные треки - минимум один остаётся в очереди."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="")

    resp = app.test_client().post(
        "/api/orders/remove", json={"items": ["A.ogg", "B.ogg"]}
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["removed"] == 1
    assert body["kept"] == ["A.ogg"]
    assert controller.mpd._queue == ["A.ogg"]


# --- тап по строке: играть (перевести наверх), НЕ удалять ------------------

def test_play_orders_by_id_moves_to_top(tmp_path) -> None:
    """Тап по ``id`` переводит трек наверх и играет; ничего не удаляется."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg", "C.ogg"], playing="A.ogg")

    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "id": "C.ogg"}
    )

    assert resp.status_code == 200 and resp.get_json()["ok"] is True
    assert controller.mpd._queue == ["C.ogg", "A.ogg", "B.ogg"]  # перемещён наверх
    assert controller.mpd._playing == "C.ogg"  # играет именно он
    assert len(controller.mpd._queue) == 3  # НИЧЕГО не удалено


def test_play_orders_enables_consume(tmp_path) -> None:
    """POST /api/play {source:"orders"} включает consume (иначе волна встаёт).

    Переход в плейлист обязан (вновь) включить MPD consume: проигранные локальные
    треки уходят из живой очереди, топ-ап видит свободное место и двигает волну.
    """
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "id": "B.ogg"}
    )

    assert resp.status_code == 200
    assert controller.mpd.consumed == [True]
    assert controller.source == SOURCE_PLAYLIST


def test_play_orders_by_id_beats_index(tmp_path) -> None:
    """``id`` приоритетнее ``index``: играет кликнутый трек, а не позиционный."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg", "C.ogg"], playing="A.ogg")

    # index=0 указывает на A, но id=C - должен играть именно C.
    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "index": 0, "id": "C.ogg"}
    )

    assert resp.status_code == 200
    assert controller.mpd._playing == "C.ogg"
    assert controller.mpd._queue[0] == "C.ogg"


def test_play_orders_by_index_fallback(tmp_path) -> None:
    """Без ``id`` работает старый позиционный ``index`` (совместимость)."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg", "C.ogg"], playing="A.ogg")

    resp = app.test_client().post("/api/play", json={"source": "orders", "index": 1})

    assert resp.status_code == 200
    assert controller.mpd._playing == "B.ogg"
    assert controller.mpd._queue[0] == "B.ogg"


def test_play_orders_unknown_id_not_found_and_untouched(tmp_path) -> None:
    """Неизвестный ``id`` (напр. хвост волны) - «Трек не найден», очередь цела."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "id": "wave:0"}
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Трек не найден"
    assert controller.mpd._queue == ["A.ogg", "B.ogg"]  # ничего не тронуто


def test_play_orders_current_track_is_full_noop(tmp_path, monkeypatch) -> None:
    """Тап по УЖЕ играющему треку: ни MPD-команд, ни consume, ни удалений."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")
    calls = []
    for name in ("move", "play_pos", "purge_streams"):
        monkeypatch.setattr(
            controller.mpd,
            name,
            lambda *args, _name=name, **kwargs: calls.append((_name, args)),
        )
    monkeypatch.setattr(
        controller,
        "purge_streams",
        lambda *args, **kwargs: calls.append(("controller.purge_streams", args)),
    )

    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "id": "A.ogg"}
    )

    assert resp.status_code == 200 and resp.get_json()["ok"] is True
    assert calls == []  # ни move, ни play_pos, ни purge_streams
    assert controller.mpd.consumed == []  # begin_playlist/consume не вызывались
    assert controller.mpd._queue == ["A.ogg", "B.ogg"]  # ничего не удалено
    assert controller.mpd._playing == "A.ogg"


def test_api_orders_hides_wave_rows_without_real_file(tmp_path) -> None:
    """``wave:``-строки есть только для пунктов, чей файл реально существует."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    wave = app.extensions["playlist_wave"]
    wave.set_wave("sig", ["Promise"])
    client = app.test_client()

    before = client.get("/api/orders").get_json()
    assert not [i for i in before["items"] if str(i["id"]).startswith("wave:")]

    wave.set_available(["Promise.ogg"])  # файл приехал на сервер
    after = client.get("/api/orders").get_json()
    rows = [i for i in after["items"] if str(i["id"]).startswith("wave:")]
    assert [row["title"] for row in rows] == ["Promise"]


# --- заказ из формы: гейт «волна грузится» --------------------------------

def _order_side_effects(monkeypatch, controller):
    effects = []
    monkeypatch.setattr(
        controller, "clear_pending", lambda *a, **k: effects.append("clear_pending")
    )
    monkeypatch.setattr(
        controller,
        "add_local",
        lambda *a, **k: effects.append("add_local") or True,
    )
    return effects


def test_order_deferred_while_wave_pending(tmp_path, monkeypatch) -> None:
    """wave.is_pending() → 202 deferred, без clear_pending/add_local/request."""
    app, controller = _app(tmp_path)
    app.extensions["playlist_wave"].set_pending(True, ttl=600)
    stub = _patch_fetcher(monkeypatch)
    effects = _order_side_effects(monkeypatch, controller)

    resp = app.test_client().post("/api/order", json={"query": "Order Me"})

    assert resp.status_code == 202
    body = resp.get_json()
    assert body["ok"] is True and body["deferred"] is True
    assert body["queued"] == []
    assert body["pending"] == 1
    assert effects == []  # clear_pending/add_local НЕ вызваны
    assert stub.requests == []
    assert stub.written_known == []
    assert stub.closed == 1
    cfg = app.extensions["radio_config"]
    stored = order_module.load_pending_orders(cfg.paths.data_dir)
    assert [item["query"] for item in stored] == ["Order Me"]


def test_order_deferred_when_request_txt_pending(tmp_path, monkeypatch) -> None:
    """Непустой request.txt на сервере → 202 deferred, без побочных эффектов."""
    app, controller = _app(tmp_path)
    stub = _patch_fetcher(monkeypatch, remote_pending=True)
    effects = _order_side_effects(monkeypatch, controller)

    resp = app.test_client().post("/api/order", json={"query": "Order Me"})

    assert resp.status_code == 202
    body = resp.get_json()
    assert body["ok"] is True and body["deferred"] is True
    assert body["queued"] == []
    assert effects == []
    assert stub.requests == []
    assert stub.written_known == []
    assert stub.closed == 1
    cfg = app.extensions["radio_config"]
    assert len(order_module.load_pending_orders(cfg.paths.data_dir)) == 1


def test_order_allowed_when_wave_not_loading(tmp_path, monkeypatch) -> None:
    """Волна не грузится: обычный заказ работает, локальное совпадение в очередь."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    cfg = app.extensions["radio_config"]
    (cfg.paths.music_dir / "Order Me.ogg").write_bytes(b"audio")
    stub = _patch_fetcher(monkeypatch)

    resp = app.test_client().post("/api/order", json={"query": "Order Me"})

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["queued"] == ["Order Me.ogg"]
    assert controller.mpd._queue == ["A.ogg", "Order Me.ogg"]  # добавлено в конец
    assert [query for query, _known in stub.requests] == ["Order Me"]
    assert app.extensions["playlist_wave"].is_pending() is True  # submit_order поднял флаг
    assert stub.closed == 1


# --- отложенные заказы: отправка, когда канал освободился ------------------

def test_deferred_order_flushed_when_channel_free(tmp_path, monkeypatch) -> None:
    """Отложенный заказ уходит при свободном канале, локальное совпадение в очередь."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    cfg = app.extensions["radio_config"]
    (cfg.paths.music_dir / "Order Me.ogg").write_bytes(b"audio")
    wave = app.extensions["playlist_wave"]

    # Канал занят - заказ принят и отложен.
    wave.set_pending(True, ttl=600)
    resp = app.test_client().post("/api/order", json={"query": "Order Me"})
    assert resp.status_code == 202
    assert order_module.load_pending_orders(cfg.paths.data_dir)

    # Канал свободен - воркер отправляет отложенное.
    wave.set_pending(False)
    stub = _patch_fetcher(monkeypatch)
    result = order_module.flush_pending_orders(cfg, controller, wave, stub)

    assert result == "Order Me"
    assert [query for query, _known in stub.requests] == ["Order Me"]
    assert "Order Me.ogg" in controller.mpd._queue  # локальное совпадение в буфере
    assert wave.is_pending() is True  # submit_order поднял флаг «грузится волна»
    assert order_module.load_pending_orders(cfg.paths.data_dir) == []


def test_deferred_order_not_flushed_while_busy(tmp_path, monkeypatch) -> None:
    """Канал занят → flush возвращает None, хранилище не трогает."""
    app, controller = _app(tmp_path)
    cfg = app.extensions["radio_config"]
    wave = app.extensions["playlist_wave"]
    order_module.enqueue_pending_order(cfg, "Busy Order")

    wave.set_pending(True, ttl=600)  # канал занят
    stub = _patch_fetcher(monkeypatch)

    assert order_module.flush_pending_orders(cfg, controller, wave, stub) is None
    assert stub.requests == []
    queries = [i["query"] for i in order_module.load_pending_orders(cfg.paths.data_dir)]
    assert queries == ["Busy Order"]  # заказ не потерян


def test_deferred_order_dedup_and_ttl(tmp_path) -> None:
    """Дубль не добавляется, протухшая запись вычищается, cap соблюдается."""
    app, _controller = _app(tmp_path)
    cfg = app.extensions["radio_config"]
    data_dir = cfg.paths.data_dir

    assert order_module.enqueue_pending_order(cfg, "Same Song", now=1000.0) == 1
    assert order_module.enqueue_pending_order(cfg, "same song", now=1001.0) == 1  # дедуп

    # Запись старше TTL вычищается при следующем добавлении.
    order_module.save_pending_orders(data_dir, [{"query": "Old", "ts": 0.0}])
    expired_now = order_module.PENDING_ORDER_TTL + 10.0
    assert order_module.enqueue_pending_order(cfg, "Fresh", now=expired_now) == 1
    assert [i["query"] for i in order_module.load_pending_orders(data_dir)] == ["Fresh"]

    # Cap: хранится не больше PENDING_ORDERS_LIMIT (старые вон).
    for i in range(order_module.PENDING_ORDERS_LIMIT + 3):
        order_module.enqueue_pending_order(cfg, f"Q{i}", now=2000.0 + i)
    items = order_module.load_pending_orders(data_dir)
    assert len(items) == order_module.PENDING_ORDERS_LIMIT
    assert items[-1]["query"] == f"Q{order_module.PENDING_ORDERS_LIMIT + 2}"


def test_api_orders_reports_deferred_count(tmp_path) -> None:
    """``GET /api/orders`` отдаёт аддитивное ``deferred`` = длина очереди заказов."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    cfg = app.extensions["radio_config"]
    order_module.enqueue_pending_order(cfg, "Later")

    payload = app.test_client().get("/api/orders").get_json()

    assert payload["deferred"] == 1
    assert "items" in payload  # структуру items не трогали


# --- /api/now: доступность «назад» ---------------------------------------

def test_now_single_local_has_no_prev(tmp_path) -> None:
    """Одна песня в буфере: «назад» недоступен, «вперёд» тоже."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    # Текущий индекс известен (song=0), как в реальном MPD.
    controller.mpd.status = lambda: {"state": "play", "song": 0, "volume": "40"}

    now = app.test_client().get("/api/now").get_json()

    assert now["source"] == "song"
    assert now["has_prev"] is False
    assert now["has_next"] is False


def test_api_source_marks_manual_choice(tmp_path) -> None:
    """Ручная смена источника через API снимает fallback автоплея."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD()
    calls = []
    app.extensions["autoplay"].note_manual_source = lambda: calls.append(True)
    controller.toggle_source = lambda: None

    resp = app.test_client().post("/api/source", json={})

    assert resp.status_code == 200
    assert calls == [True]


def test_api_play_station_marks_manual_choice(tmp_path) -> None:
    """Ручной выбор станции через API тоже снимает fallback."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD()
    calls = []
    app.extensions["autoplay"].note_manual_source = lambda: calls.append(True)
    controller.play_station = lambda *a, **k: None

    resp = app.test_client().post("/api/play/station/europa-plus")

    assert resp.status_code == 200
    assert calls == [True]


def test_now_two_locals_have_prev(tmp_path) -> None:
    """Две локальные записи: «назад» в кольцевом буфере доступен."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")
    controller.mpd.status = lambda: {"state": "play", "song": 0, "volume": "40"}

    now = app.test_client().get("/api/now").get_json()

    assert now["source"] == "song"
    assert now["has_prev"] is True
    assert now["has_next"] is True

