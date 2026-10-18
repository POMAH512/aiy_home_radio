"""Тесты API «Мой плейлист»: защита текущего/последнего трека буфера."""

from __future__ import annotations

import contextlib
from pathlib import Path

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
    """Текущий (по currentsong) не съёмный, остальные — съёмные, при song == -1."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    payload = app.test_client().get("/api/orders").get_json()
    items = _local_items(payload)

    assert items["A.ogg"]["removable"] is False  # текущий/загруженный
    assert items["B.ogg"]["removable"] is True


def test_removable_flag_single_local_not_removable(tmp_path) -> None:
    """Единственный локальный трек — не съёмный (буфер не должен опустеть)."""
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
    assert resp.get_json()["error"] == "Играет сейчас — убрать нельзя"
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
    """Единственный локальный трек не убираем — иначе буфер опустеет."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["only.ogg"], playing="")

    resp = app.test_client().post("/api/orders/remove", json={"items": ["only.ogg"]})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Нельзя убрать последний трек буфера"
    assert controller.mpd._queue == ["only.ogg"]


def test_remove_all_locals_keeps_one(tmp_path) -> None:
    """Попытка убрать все локальные треки — минимум один остаётся в очереди."""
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

    # index=0 указывает на A, но id=C — должен играть именно C.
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
    """Неизвестный ``id`` (напр. хвост волны) — «Трек не найден», очередь цела."""
    app, controller = _app(tmp_path)
    controller.mpd = FakeMPD(queue=["A.ogg", "B.ogg"], playing="A.ogg")

    resp = app.test_client().post(
        "/api/play", json={"source": "orders", "id": "wave:0"}
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Трек не найден"
    assert controller.mpd._queue == ["A.ogg", "B.ogg"]  # ничего не тронуто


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
