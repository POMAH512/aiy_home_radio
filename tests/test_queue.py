"""Тесты живой очереди «Моего плейлиста» (MPD заглушён)."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path

from radio import tracklog as tracklog_mod
from radio.config import Config
from radio.control import SOURCE_PLAYLIST, RadioController
from radio.playlist import PlaylistManager


class FakeMPD:
    """Заглушка MPDController: очередь, текущий трек, consume."""

    def __init__(self, queue=None, playing=None):
        self._queue = list(queue or [])
        self._playing = playing if playing is not None else (self._queue[0] if self._queue else None)
        self.consume_enabled = None
        self.deleted = []
        self.ops = []

    # lifecycle
    def locked(self):
        return contextlib.nullcontext()

    def update(self, path=""):
        pass

    def wait_update(self, timeout=10.0):
        pass

    def consume(self, enabled):
        self.consume_enabled = bool(enabled)

    def add(self, path):
        self._queue.append(Path(path).name)

    def move(self, from_pos, to_pos):
        item = self._queue.pop(from_pos)
        self._queue.insert(to_pos, item)
        self.ops.append(("move", from_pos, to_pos))

    def play_pos(self, pos):
        if 0 <= pos < len(self._queue):
            self._playing = self._queue[pos]
        self.ops.append(("play_pos", pos))

    def purge_streams(self):
        kept = [f for f in self._queue if not f.startswith(("http://", "https://"))]
        removed = len(self._queue) - len(kept)
        self._queue = kept
        return removed

    def play(self):
        pass

    def pause(self):
        pass

    # state
    def status(self):
        try:
            song = self._queue.index(self._playing)
        except (ValueError, TypeError):
            song = None
        return {"state": "play", "song": song}

    def current(self):
        return {"file": self._playing} if self._playing else {}

    def queue(self):
        return [
            {"file": f, "pos": i, "title": "", "artist": ""}
            for i, f in enumerate(self._queue)
        ]

    def next(self):
        if self._playing in self._queue:
            i = self._queue.index(self._playing)
            if i + 1 < len(self._queue):
                self._playing = self._queue[i + 1]

    def delete_pos(self, pos):
        self.deleted.append(pos)
        if 0 <= pos < len(self._queue):
            self._queue.pop(pos)

    def delete_file(self, name):
        base = Path(name).name
        kept = [f for f in self._queue if Path(f).name != base]
        removed = len(kept) != len(self._queue)
        self._queue = kept
        if removed:
            self.deleted.append(name)
            self.ops.append(("delete_file", name))
        return removed


def _controller(tmp_path, names=()):
    ctrl = RadioController(Config())
    music = Path(tmp_path) / "music"
    music.mkdir(parents=True, exist_ok=True)
    for name in names:
        (music / name).write_bytes(b"x")
    ctrl.playlist = PlaylistManager(music)
    ctrl.history_path = Path(tmp_path) / "play_history.json"
    # Сервис истории держит каталог/файл истории из конфига - переводим на temp.
    ctrl.tracklog.music_dir = music
    ctrl.tracklog.history_path = ctrl.history_path
    return ctrl


# --- play_playlist: возврат к списку без стирания очереди ----------------

def test_play_playlist_plays_first_local_without_clearing(tmp_path) -> None:
    """Без имени играем первый локальный трек; очередь не стирается."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing=None)
    ctrl.play_playlist()
    assert ctrl.mpd.consume_enabled is True
    assert ctrl.mpd.current()["file"] == "a.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["a.ogg", "b.ogg"]


def test_play_playlist_named_moves_to_front(tmp_path) -> None:
    """Именованный трек переводится в начало очереди и играет (прочее цело)."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg", "c.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg", "c.ogg"], playing="a.ogg")
    ctrl.play_playlist("c.ogg")
    assert ctrl.mpd.current()["file"] == "c.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["c.ogg", "a.ogg", "b.ogg"]


def test_play_playlist_empty_speaks(tmp_path, monkeypatch) -> None:
    """Нет локальных треков в очереди - озвучиваем «Мой плейлист пуст»."""
    ctrl = _controller(tmp_path)
    ctrl.mpd = FakeMPD(queue=[])
    spoken = []
    monkeypatch.setattr(ctrl, "speak", lambda text: spoken.append(text))
    ctrl.play_playlist()
    assert spoken == ["Мой плейлист пуст"]


# --- next / queue --------------------------------------------------------

def test_next_deletes_left_track(tmp_path) -> None:
    """``next`` в плейлисте убирает покинутый трек из очереди."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg", "c.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg", "c.ogg"], playing="a.ogg")
    ctrl.source = SOURCE_PLAYLIST

    ctrl.next()

    assert ctrl.mpd.current()["file"] == "b.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["b.ogg", "c.ogg"]


def test_prev_orders_plays_last_and_drops_current(tmp_path) -> None:
    """«Назад»: последний трек буфера переезжает в начало, текущий удаляется."""
    ctrl = _controller(tmp_path, ["A.ogg", "B.ogg", "C.ogg"])
    ctrl.config.youtubot.remove_played_files = True
    ctrl.mpd = FakeMPD(queue=["A.ogg", "B.ogg", "C.ogg"], playing="A.ogg")
    ctrl.source = SOURCE_PLAYLIST

    ctrl.prev()

    assert ("move", 2, 0) in ctrl.mpd.ops
    assert ("play_pos", 0) in ctrl.mpd.ops
    assert ("delete_file", "A.ogg") in ctrl.mpd.ops
    assert ctrl.mpd.current()["file"] == "C.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["C.ogg", "B.ogg"]

    music = ctrl.playlist.music_dir
    assert not (music / "A.ogg").exists()  # прежний играющий удалён
    assert (music / "B.ogg").exists()
    assert (music / "C.ogg").exists()


def test_prev_orders_single_track_is_noop(tmp_path) -> None:
    """Единственный трек буфера: «назад» ничего не делает (ни команд, ни удалений)."""
    ctrl = _controller(tmp_path, ["A.ogg"])
    ctrl.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    ctrl.source = SOURCE_PLAYLIST

    ctrl.prev()

    assert ctrl.mpd.ops == []
    assert ctrl.mpd.deleted == []
    assert ctrl.mpd.current()["file"] == "A.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["A.ogg"]
    assert (ctrl.playlist.music_dir / "A.ogg").exists()


def test_next_single_local_track_is_noop(tmp_path) -> None:
    """Одна локальная запись в буфере: «вперёд» ничего не удаляет и не меняет."""
    ctrl = _controller(tmp_path, ["A.ogg"])
    ctrl.mpd = FakeMPD(queue=["A.ogg"], playing="A.ogg")
    ctrl.source = SOURCE_PLAYLIST

    ctrl.next()

    assert ctrl.mpd.ops == []
    assert ctrl.mpd.deleted == []
    assert ctrl.mpd.current()["file"] == "A.ogg"
    assert [e["file"] for e in ctrl.mpd.queue()] == ["A.ogg"]
    assert ctrl.source == SOURCE_PLAYLIST
    assert (ctrl.playlist.music_dir / "A.ogg").exists()


def test_next_on_empty_queue_is_noop(tmp_path) -> None:
    """Пустая очередь: «вперёд» тихо ничего не делает (MPD на пустом плейлисте падает)."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.mpd = FakeMPD(queue=[], playing=None)
    ctrl.source = SOURCE_PLAYLIST
    called = []
    ctrl.mpd.next = lambda: called.append(True)  # type: ignore[method-assign]

    ctrl.next()

    assert called == []
    assert ctrl.mpd.queue() == []


def test_queue_order_and_playing_flag(tmp_path) -> None:
    """Очередь отдаётся в порядке проигрывания, с флагом playing."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="b.ogg")

    entries = ctrl.playlist_queue()

    assert [e["name"] for e in entries] == ["a.ogg", "b.ogg"]
    assert [e["playing"] for e in entries] == [False, True]


def test_queue_skips_streams(tmp_path) -> None:
    """Потоковые записи (радио) в список очереди не попадают."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.mpd = FakeMPD(queue=["http://stream.example/x", "a.ogg"], playing="a.ogg")
    assert [e["name"] for e in ctrl.playlist_queue()] == ["a.ogg"]


def test_remove_from_queue_keeps_file(tmp_path) -> None:
    """Удаление из очереди НЕ удаляет файл на диске (кэш цел)."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="a.ogg")

    assert ctrl.remove_from_queue("b.ogg") is True

    assert [e["file"] for e in ctrl.mpd.queue()] == ["a.ogg"]
    assert (ctrl.playlist.music_dir / "b.ogg").exists()


# --- удаление проигранного файла (транзитный буфер) ----------------------

def test_note_current_deletes_left_file(tmp_path) -> None:
    """Файл, ушедший из очереди (проигран через consume), удаляется при флаге."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.config.youtubot.remove_played_files = True
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="a.ogg")
    music = ctrl.playlist.music_dir

    ctrl.note_current({"file": "a.ogg"})  # начали играть «a»
    assert (music / "a.ogg").exists()

    ctrl.mpd._queue = ["b.ogg"]  # «a» проигран и ушёл из очереди (MPD consume)
    ctrl.mpd._playing = "b.ogg"
    ctrl.note_current({"file": "b.ogg"})  # сменился текущий трек

    assert not (music / "a.ogg").exists()  # файл удалён
    assert (music / "b.ogg").exists()  # текущий/в очереди - цел


def test_note_current_keeps_queued_file(tmp_path) -> None:
    """Файл, ещё стоящий в очереди, НЕ удаляем."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="b.ogg")
    music = ctrl.playlist.music_dir

    ctrl.note_current({"file": "a.ogg"})
    ctrl.note_current({"file": "b.ogg"})  # «a» ещё в очереди

    assert (music / "a.ogg").exists()


def test_note_current_ignores_streams(tmp_path) -> None:
    """Потоковые «файлы» не удаляем и не падаем."""
    ctrl = _controller(tmp_path, [])
    ctrl.mpd = FakeMPD(queue=["http://stream"], playing="http://stream")

    ctrl.note_current({"file": "http://old"})
    ctrl.note_current({"file": "http://stream"})  # без исключений


def test_poll_track_change_marks_once_per_track(tmp_path, monkeypatch) -> None:
    """Серверный такт помечает трек при смене и не дублирует пометку."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="a.ogg")
    marked = []
    monkeypatch.setattr(
        tracklog_mod.library, "mark_played", lambda path, name: marked.append(name)
    )

    ctrl.poll_track_change()
    ctrl.poll_track_change()  # тот же трек - повторной пометки нет
    assert marked == ["a.ogg"]

    ctrl.mpd._playing = "b.ogg"  # трек реально сменился
    ctrl.poll_track_change()
    assert marked == ["a.ogg", "b.ogg"]


# --- удаление файлов только по флагу remove_played_files ------------------

def test_unlink_local_keeps_file_by_default(tmp_path, caplog) -> None:
    """Флаг выключен: файл остаётся, отложенных удалений нет, INFO не пишется."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.mpd = FakeMPD(queue=[], playing="")

    with caplog.at_level(logging.INFO, logger="radio.tracklog"):
        ctrl.tracklog.delete_left_file("a.ogg")
        ctrl.tracklog.unlink_local("a.ogg")

    assert (ctrl.playlist.music_dir / "a.ogg").exists()
    assert ctrl.tracklog.pending_delete == []
    assert "Удалён проигранный трек" not in caplog.text


def test_unlink_local_deletes_with_flag(tmp_path) -> None:
    """Флаг включён: файл удаляется, как раньше."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.config.youtubot.remove_played_files = True

    ctrl.tracklog.unlink_local("a.ogg")

    assert not (ctrl.playlist.music_dir / "a.ogg").exists()


def test_flush_pending_deletes_clears_when_flag_off(tmp_path) -> None:
    """При выключенном флаге отложенный список всегда пуст."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.mpd = FakeMPD(queue=["b.ogg"], playing="b.ogg")
    ctrl.tracklog.pending_delete = ["a.ogg"]

    ctrl.flush_pending_deletes()

    assert ctrl.tracklog.pending_delete == []
    assert (ctrl.playlist.music_dir / "a.ogg").exists()


# --- защита текущего/последнего трека буфера -----------------------------

def test_delete_left_never_deletes_current(tmp_path) -> None:
    """Текущий/загруженный трек не удаляем, даже если очередь «пуста» (song == -1)."""
    ctrl = _controller(tmp_path, ["c.ogg"])
    ctrl.mpd = FakeMPD(queue=[], playing="c.ogg")  # пауза/стоп, currentsong = c.ogg
    ctrl.tracklog.last_marked = "c.ogg"

    ctrl.tracklog.delete_left_file("c.ogg")

    assert (ctrl.playlist.music_dir / "c.ogg").exists()
    assert ctrl.tracklog.pending_delete == []


def test_delete_left_keeps_last_local_until_replacement(tmp_path) -> None:
    """Последний локальный файл держим, пока в очереди нет замены."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.config.youtubot.remove_played_files = True
    ctrl.mpd = FakeMPD(queue=[], playing="")  # очередь опустела, ничего не загружено
    ctrl.tracklog.last_marked = "a.ogg"

    ctrl.tracklog.delete_left_file("a.ogg")
    assert (ctrl.playlist.music_dir / "a.ogg").exists()  # держим - буфер был бы пуст
    assert "a.ogg" in ctrl.tracklog.pending_delete

    # Появилась замена - отложенный файл можно удалить.
    ctrl.mpd._queue = ["b.ogg"]
    ctrl.mpd._playing = "b.ogg"
    ctrl.flush_pending_deletes()

    assert not (ctrl.playlist.music_dir / "a.ogg").exists()
    assert ctrl.tracklog.pending_delete == []


def test_delete_left_deletes_when_replacement_exists(tmp_path) -> None:
    """Есть другой локальный трек в очереди - покинутый удаляем сразу."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.config.youtubot.remove_played_files = True
    ctrl.mpd = FakeMPD(queue=["b.ogg"], playing="b.ogg")
    ctrl.tracklog.last_marked = "b.ogg"

    ctrl.tracklog.delete_left_file("a.ogg")

    assert not (ctrl.playlist.music_dir / "a.ogg").exists()


# --- removal_plan: что можно убирать из очереди --------------------------

def test_removal_plan_paused_song_minus_one_blocks_current(tmp_path) -> None:
    """Текущий определяется по файлу: при ``song == -1`` он не съёмный."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="a.ogg")

    plan = ctrl.removal_plan(["a.ogg"])

    assert plan["positions"] == []
    assert plan["current_hit"] is True
    assert plan["blocked"] == ["a.ogg"]


def test_removal_plan_allows_non_current(tmp_path) -> None:
    """Не текущий трек (пока есть замена) - убираем."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="a.ogg")

    plan = ctrl.removal_plan(["b.ogg"])

    assert plan["positions"] == [1]
    assert plan["kept"] == []


def test_removal_plan_keeps_single_last_local(tmp_path) -> None:
    """Единственный локальный трек (не текущий) не убираем - буфер не пустеет."""
    ctrl = _controller(tmp_path, ["a.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg"], playing="")

    plan = ctrl.removal_plan(["a.ogg"])

    assert plan["positions"] == []
    assert plan["kept"] == ["a.ogg"]


def test_removal_plan_remove_all_keeps_one(tmp_path) -> None:
    """Попытка убрать все локальные - минимум один остаётся."""
    ctrl = _controller(tmp_path, ["a.ogg", "b.ogg"])
    ctrl.mpd = FakeMPD(queue=["a.ogg", "b.ogg"], playing="")

    plan = ctrl.removal_plan(["a.ogg", "b.ogg"])

    assert len(plan["positions"]) == 1
    assert plan["kept"] == ["a.ogg"]  # ближайший к началу очереди остаётся

