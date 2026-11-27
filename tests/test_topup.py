"""Тесты топ-апа ЖИВОЙ очереди «Моего плейлиста» (порт rpi _replenish)."""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from radio import library
from radio.config import Config
from radio.control import RadioController
from radio.order import (
    _later_file_exists,
    _wave_incoming,
    known_snapshot_lines,
    load_known_ids,
    local_audio_names,
    local_refill_names,
    manifest_entries,
    record_known_id,
    top_up_tick,
    wave_payload,
)
from radio.wave import WaveState


def make_config(
    tmp_path,
    buffer_size=500,
    wave_size=6,
    stall=120.0,
    stale=1800.0,
    list_target=3,
    request_margin=1,
    delete=True,
    local_refill=True,
    repeat_guard_minutes=240,
):
    """Минимальный конфиг (duck-typed) для order.top_up_tick."""
    return SimpleNamespace(
        paths=SimpleNamespace(
            music_dir=Path(tmp_path) / "music",
            data_dir=Path(tmp_path) / "data",
        ),
        youtubot=SimpleNamespace(
            buffer_size=buffer_size,
            wave_size=wave_size,
            sync_batch_size=2,
            sync_batch_sleep=0.0,
            pending_seconds=300.0,
            wave_stall_seconds=stall,
            delete_remote_after_download=delete,
            request_filename="request.txt",
        ),
        autoplay=SimpleNamespace(
            enabled=True,
            list_target=list_target,
            poll_interval=30.0,
            wave_stall_seconds=stall,
            request_stale_seconds=stale,
            request_margin=request_margin,
            server_refill_at=1,
            local_refill=local_refill,
            repeat_guard_minutes=repeat_guard_minutes,
        ),
    )


class StubFetcher:
    """Заглушка YtFetcher: манифест, серверные файлы и request.txt (без сети)."""

    def __init__(self, manifest="", server_files=None, request_present=False):
        self.manifest = manifest
        self.server = list(server_files or [])
        self.request_present = request_present
        self.downloaded = []
        self.deleted = []
        self.known = []

    def list_remote_media(self):
        return list(self.server)

    def read_playlist_raw(self):
        return self.manifest

    def remote_exists(self, name):
        return self.request_present

    def download(self, filename, local_dir):
        target = Path(local_dir) / Path(filename).name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        self.downloaded.append(Path(filename).name)
        if filename in self.server:
            self.server.remove(filename)
        return target

    def delete_remote(self, filename):
        self.deleted.append(filename)
        if filename in self.server:
            self.server.remove(filename)

    def write_known(self, names):
        self.known.append(list(names))

    def close(self):
        pass


class EmptyRequestFetcher(StubFetcher):
    """``request.txt`` присутствует, но пуст (0 байт) — сервер уже «съел» запрос."""

    def request_pending(self):
        return False


class FakeQueue:
    """Заглушка живой очереди MPD (adapter интерфейса воркера)."""

    def __init__(self, files=None, playing=0):
        self.files = list(files or [])
        self.playing = playing
        self.updates = 0

    def queue_files(self):
        return list(self.files)

    def add_local(self, name):
        base = Path(name).name
        if base in self.files:
            return False
        self.files.append(base)
        return True

    def after_download(self):
        self.updates += 1


class CtrlMPD:
    """Мини-MPD для RadioController (`queue`/`status`/`delete_pos`/`add`)."""

    def __init__(self, files=None, playing=None):
        self.files = list(files or [])
        self.playing = playing

    def queue(self):
        return [{"file": name, "pos": i} for i, name in enumerate(self.files)]

    def status(self):
        return {"song": self.playing}

    def delete_pos(self, pos):
        self.files.pop(pos)
        if self.playing is not None and pos < self.playing:
            self.playing -= 1

    def add(self, name):
        self.files.append(Path(name).name)

    def update(self, path=""):
        pass

    def wait_update(self, timeout=10.0):
        pass

    def locked(self):
        return contextlib.nullcontext()


# --- топ-ап очереди -------------------------------------------------------

def test_topup_fills_queue_to_target_in_order(tmp_path) -> None:
    """Очередь дотягивается до ``list_target``: библиотека + скачанное, по порядку."""
    cfg = make_config(tmp_path, list_target=3)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Lib One.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Lib One\nSrv Two\nSrv Three\nSrv Four",
        server_files=["Srv Two.ogg", "Srv Three.ogg", "Srv Four.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Lib One.ogg", "Srv Two.ogg", "Srv Three.ogg"]
    assert queue.files == ["Lib One.ogg", "Srv Two.ogg", "Srv Three.ogg"]
    assert wave.read()[2] == 3
    assert wave.remaining() == ["Srv Four"]
    assert fetcher.downloaded == ["Srv Two.ogg", "Srv Three.ogg"]
    assert queue.updates == 2  # mpd.update после каждого скачивания
    # Файлы скачаны в библиотеку (кэш), known.txt обновлён.
    assert set(local_audio_names(music)) == {"Lib One.ogg", "Srv Two.ogg", "Srv Three.ogg"}
    assert fetcher.known


def test_topup_skips_item_when_later_server_file_exists(tmp_path) -> None:
    """Недоступный пункт, файл следующего уже приехал → сразу пропускаем (не виснем)."""
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Gone\nLater", server_files=["Later.ogg"], request_present=False
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Later.ogg"]
    assert queue.files == ["Later.ogg"]
    assert wave.read()[2] == 2  # оба пункта пройдены


def test_topup_skips_recently_played_item(tmp_path) -> None:
    """Пункт, игравший в окне антиповтора, не ставится второй раз (и не качается)."""
    cfg = make_config(tmp_path, list_target=3, repeat_guard_minutes=240)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Repeat.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Repeat.ogg": time.time()}), encoding="utf-8"
    )
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Repeat\nFresh", server_files=["Fresh.ogg"], request_present=False
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Fresh.ogg"]
    assert queue.files == ["Fresh.ogg"]  # повтора нет
    assert wave.read()[2] == 2  # пропущенный пункт пройден курсором


def test_topup_does_not_redownload_existing_file(tmp_path) -> None:
    """Файл уже на диске: пункт манифеста ставится из библиотеки, без скачивания."""
    cfg = make_config(tmp_path, list_target=3, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Old.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Old", server_files=["Old.ogg"], request_present=False
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)

    assert fetcher.downloaded == []  # не перекачиваем
    assert queue.files == ["Old.ogg"]


def test_topup_manifest_wins_over_local_library(tmp_path) -> None:
    """Волна — первый источник: серверный пункт качается, даже если библиотека полна."""
    cfg = make_config(tmp_path, list_target=2)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    for name in ("Lib A.ogg", "Lib B.ogg", "Lib C.ogg"):
        (music / name).write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Srv One",
        server_files=["Srv One.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"][0] == "Srv One.ogg"  # волна впереди библиотеки
    assert fetcher.downloaded == ["Srv One.ogg"]
    assert wave.read()[2] == 1  # курсор прошёл пункт
    # Добор из библиотеки — только чтобы дотянуть до target.
    assert len(queue.files) == 2


def test_topup_evicts_oldest_when_buffer_exceeded(tmp_path) -> None:
    """Потолок библиотеки: перед скачиванием вытесняется самый давний (LRU)."""
    cfg = make_config(tmp_path, list_target=2, buffer_size=2, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Old.ogg").write_bytes(b"x")
    (music / "Keep.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Old.ogg": 1000.0, "Keep.ogg": time.time()}), encoding="utf-8"
    )
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Srv", server_files=["Srv.ogg"], request_present=False
    )
    queue = FakeQueue(["Keep.ogg"])

    top_up_tick(cfg, wave, fetcher, queue)

    assert not (music / "Old.ogg").exists()  # самый давний вытеснен
    assert (music / "Keep.ogg").exists()  # в очереди — защищён
    assert (music / "Srv.ogg").exists()
    assert queue.files == ["Keep.ogg", "Srv.ogg"]


def test_topup_keep_protects_queue_file_from_eviction(tmp_path) -> None:
    """Файл из очереди (в т.ч. играющий) не вытесняется даже как самый давний."""
    cfg = make_config(tmp_path, list_target=2, buffer_size=1, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Playing.ogg").write_bytes(b"x")
    (music / "Second.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Playing.ogg": 1000.0, "Second.ogg": time.time()}),
        encoding="utf-8",
    )
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Srv", server_files=["Srv.ogg"], request_present=False
    )
    queue = FakeQueue(["Playing.ogg"])

    top_up_tick(cfg, wave, fetcher, queue)

    assert (music / "Playing.ogg").exists()  # играющий защищён
    assert not (music / "Second.ogg").exists()  # вытеснен следующий по давности


def test_known_snapshot_lines_v2_marker_and_ids(tmp_path) -> None:
    """known.txt v2: маркер + ``id|norm`` для известных, ``norm`` для остальных."""
    cfg = make_config(tmp_path, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "With Id.ogg").write_bytes(b"x")
    (music / "Plain.ogg").write_bytes(b"x")
    (data / "known_ids.json").write_text(
        json.dumps({"with id": "VID123"}), encoding="utf-8"
    )

    lines = known_snapshot_lines(cfg)

    assert lines[0] == "#v2"
    assert "VID123|with id" in lines
    assert "plain" in lines


def test_manifest_entries_parses_v2_columns(tmp_path) -> None:
    """Манифест v2: ``название<TAB>id<TAB>длительность`` → title и id-карта."""
    text = "First Song\tVID1\t3:45\nSecond Song\tVID2\t4:10\n"

    _sig, titles, ids, hints = manifest_entries(text)

    assert titles == ["First Song", "Second Song"]
    assert ids == {"first song": "VID1", "second song": "VID2"}
    assert hints == {}


def test_manifest_entries_parses_client_norm_hint(tmp_path) -> None:
    """4-е поле — норма локального файла (сервер прислал для знакомого пункта)."""
    text = "Grigory Leps - Waterfall\tVID9\t4:00\tгригорий лепс водопадом\n"

    _sig, titles, ids, hints = manifest_entries(text)

    assert titles == ["Grigory Leps - Waterfall"]
    assert hints == {"grigory leps waterfall": "григорий лепс водопадом"}
    # id доступен и по норме-подсказке — после подстановки имени файла.
    assert ids["григорий лепс водопадом"] == "VID9"


def test_manifest_entries_ignores_blank_hint(tmp_path) -> None:
    """Пустое 4-е поле (новый трек) подсказкой не считается."""
    text = "Fresh\tVID1\t3:45\t\n"

    _sig, _titles, _ids, hints = manifest_entries(text)

    assert hints == {}


def test_manifest_entries_ignores_short_hint(tmp_path) -> None:
    """Короткая подсказка (``ай``) не должна подменять заказанный трек.

    Регресс: «ай» — подстрока «трогай», сервер присылал её как подсказку для
    «Не трогай осень», клиент ставил чужой `АЙ.ogg` и запоминал ложную связку id.
    """
    text = "БУТЫРКА - Не трогай осень\tVID9\t5:45\tай\n"

    _sig, _titles, ids, hints = manifest_entries(text)

    assert hints == {}
    assert "ай" not in ids


def test_known_snapshot_skips_short_norms(tmp_path) -> None:
    """В known.txt не выкладываем короткие нормы: они ловят чужие названия."""
    cfg = make_config(tmp_path)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "АЙ.ogg").write_bytes(b"x")
    (music / "Long Name.ogg").write_bytes(b"x")

    lines = known_snapshot_lines(cfg)

    assert "ай" not in lines
    assert "long name" in lines


def test_record_known_id_ignores_short_norm(tmp_path) -> None:
    """Короткие нормы не сохраняем в индексе id (иначе дедуп травится)."""
    cfg = make_config(tmp_path)
    Path(cfg.paths.data_dir).mkdir(parents=True, exist_ok=True)

    record_known_id(cfg, "АЙ.ogg", "VID9")

    assert load_known_ids(Path(cfg.paths.data_dir)) == {}


def test_explicit_order_first_item_bypasses_repeat_guard(tmp_path) -> None:
    """Явно заказанную песню антиповтор не выбрасывает (даже если играла)."""
    cfg = make_config(tmp_path, list_target=1, repeat_guard_minutes=240)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Ordered.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Ordered.ogg": time.time()}), encoding="utf-8"
    )
    wave = WaveState(tmp_path / "wave_state.json")
    wave.set_explicit_query("ordered")
    fetcher = StubFetcher(
        manifest="Ordered\tVID1\t3:45",
        server_files=["Ordered.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Ordered.ogg"]
    assert wave.explicit_query() == ""


def test_pending_not_cleared_by_missing_request_with_old_manifest(tmp_path) -> None:
    """request исчез, но старый непустой манифест — это гонка, pending не снимаем.

    Сервер пишет ``playlist.txt`` и удаляет ``request.txt`` не атомарно; если
    погасить pending в этот момент, воркер уйдёт в простой (очередь полна) и
    новый манифест не прочитает — заказ зависнет (баг 27.11.2026).
    """
    cfg = make_config(tmp_path, list_target=3, repeat_guard_minutes=0)
    wave = WaveState(tmp_path / "wave_state.json")
    sig, titles, _ids, _hints = manifest_entries("Old One\nOld Two")
    wave.set_wave(sig, titles)
    wave.set_pending(True, ttl=1000.0)
    fetcher = StubFetcher(
        manifest="Old One\nOld Two",
        server_files=[],
        request_present=False,
    )
    queue = FakeQueue(["x.ogg", "y.ogg", "z.ogg"])

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["new_wave"] is False
    assert result["pending"] is True


def test_autoplay_first_item_still_respects_repeat_guard(tmp_path) -> None:
    """Без явного заказа антиповтор работает как раньше."""
    cfg = make_config(tmp_path, list_target=1, repeat_guard_minutes=240)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Ordered.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Ordered.ogg": time.time()}), encoding="utf-8"
    )
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Ordered\tVID1\t3:45",
        server_files=["Ordered.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []


def test_topup_records_video_id_after_download(tmp_path) -> None:
    """После скачивания id из манифеста сохраняется в known_ids.json."""
    cfg = make_config(tmp_path, list_target=1, repeat_guard_minutes=0)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Fresh\tVID123\t3:45",
        server_files=["Fresh.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)

    assert fetcher.downloaded == ["Fresh.ogg"]
    assert load_known_ids(Path(cfg.paths.data_dir)) == {"fresh": "VID123"}


def test_topup_records_id_for_existing_file_without_download(tmp_path) -> None:
    """Файл уже на диске: id запоминается, повторного скачивания нет."""
    cfg = make_config(tmp_path, list_target=1, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Fresh.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Fresh\tVID123\t3:45",
        server_files=["Fresh.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)

    assert fetcher.downloaded == []
    assert load_known_ids(Path(cfg.paths.data_dir)) == {"fresh": "VID123"}


def test_topup_records_id_for_repeat_skipped_by_guard(tmp_path) -> None:
    """Повтор пропущен, но id запоминается — сервер отсечёт его по id дальше."""
    cfg = make_config(tmp_path, list_target=1, repeat_guard_minutes=240)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    data = Path(cfg.paths.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (music / "Repeat.ogg").write_bytes(b"x")
    (data / "play_history.json").write_text(
        json.dumps({"Repeat.ogg": time.time()}), encoding="utf-8"
    )
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Repeat\tVID9\t4:00",
        server_files=["Repeat.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []  # повтор не поставлен
    assert queue.files == []
    assert fetcher.downloaded == []
    assert load_known_ids(data) == {"repeat": "VID9"}


def test_local_refill_skips_empty_files(tmp_path) -> None:
    """Нулевые файлы не предлагаем: MPD их не принимает (No such directory)."""
    music = Path(tmp_path) / "music"
    music.mkdir()
    (music / "Bad.ogg").write_bytes(b"")
    (music / "Good.ogg").write_bytes(b"x")

    names = local_refill_names(music, set(), {}, 5)

    assert names == ["Good.ogg"]


def test_topup_fallback_skips_file_mpd_rejected(tmp_path) -> None:
    """Страховочный добор: MPD не принял файл — пункт не считается забранным."""
    cfg = make_config(tmp_path, list_target=2, repeat_guard_minutes=0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Old.ogg").write_bytes(b"x")
    (music / "Fresh.ogg").write_bytes(b"x")
    os.utime(music / "Old.ogg", (1000.0, 1000.0))  # самый давний — его и берём первым
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="", server_files=[], request_present=False)

    class RejectingQueue(FakeQueue):
        def add_local(self, name):
            if Path(str(name)).name == "Old.ogg":
                return False  # MPD отказал (битый файл)
            return super().add_local(name)

    queue = RejectingQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Fresh.ogg"]
    assert queue.files == ["Fresh.ogg"]


def test_topup_skips_missing_items_and_empties_tail(tmp_path) -> None:
    """Пункта нет ни на диске, ни на сервере — пропускаем сразу, хвост пустеет.

    Сервер пишет манифест ПОСЛЕ загрузки файлов, поэтому ждать нечего; пустой
    хвост — сигнал автопродлению заказать новую волну.
    """
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Missing One\nMissing Two", server_files=[], request_present=False
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert queue.files == []
    assert wave.read()[2] == 2  # оба пункта пройдены
    assert wave.remaining() == []  # хвост пуст → автопродление закажет новую
    assert wave.read()[3] is None  # окно ожидания не открывалось


def test_topup_skips_missing_item_with_request_pending(tmp_path) -> None:
    """Висящий request.txt не держит недоставляемый пункт — пропускаем."""
    cfg = make_config(tmp_path, list_target=3, stale=1800.0)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="Missing", server_files=[], request_present=True)
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert wave.read()[2] == 1
    assert wave.remaining() == []


def test_topup_downloads_even_when_request_pending(tmp_path) -> None:
    """Висящий request.txt не мешает забрать уже готовый серверный файл."""
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Ready",
        server_files=["Ready.ogg"],
        request_present=True,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Ready.ogg"]
    assert queue.files == ["Ready.ogg"]
    assert fetcher.downloaded == ["Ready.ogg"]


def test_topup_skips_last_missing_item(tmp_path) -> None:
    """Последний пункт без файла не держим «полом»: пропускаем и просим новую волну."""
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="Only", server_files=[], request_present=False)
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert wave.read()[2] == 1
    assert wave.remaining() == []


def test_topup_late_server_file_still_picked_up(tmp_path) -> None:
    """Файл доехал после пропуска волны — страховочный путь забирает его."""
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Missing One\nMissing Two", server_files=[], request_present=False
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)
    assert wave.remaining() == []

    fetcher.server.append("Late.ogg")  # файл доехал после скипа
    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["Late.ogg"]
    assert queue.files == ["Late.ogg"]


def test_topup_skips_item_without_file(tmp_path) -> None:
    """Пункт без файла (нет ни на диске, ни на сервере) пропускается курсором."""
    cfg = make_config(tmp_path, list_target=3)
    library.add_known(library.known_path(cfg.paths.data_dir), "этажи")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Этажи", server_files=[], request_present=False
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    # «Диск = хранилище»: файла нет ни на диске, ни на сервере → пропускаем.
    assert result["added"] == []
    assert wave.read()[2] == 1
    assert wave.remaining() == []


def test_wave_incoming_ignores_empty_request(tmp_path) -> None:
    """Пустой (0-байтный) request.txt НЕ считается «входящей волной»."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "wave_state.json")

    present = StubFetcher(request_present=True)  # заглушка без request_pending
    assert _wave_incoming(wave, present, cfg) is True

    empty = EmptyRequestFetcher(request_present=True)  # файл есть, но пуст
    assert _wave_incoming(wave, empty, cfg) is False


def test_drain_when_full_ignores_empty_request(tmp_path) -> None:
    """Очередь полна + пустой request.txt: готовые файлы сервера «спасаются»."""
    cfg = make_config(tmp_path, list_target=1)
    wave = WaveState(tmp_path / "wave_state.json")
    wave.set_wave("sig", ["In Queue", "Ready"])
    fetcher = EmptyRequestFetcher(
        manifest="In Queue\nReady",
        server_files=["Ready.ogg"],
        request_present=True,
    )
    queue = FakeQueue(files=["In Queue.ogg"])

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["drained"] == ["Ready.ogg"]
    assert (Path(cfg.paths.music_dir) / "Ready.ogg").is_file()


def test_topup_refills_after_consume(tmp_path) -> None:
    """Проигранный (consume) трек уходит из очереди — добор заполняет снова."""
    cfg = make_config(tmp_path, list_target=2)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="A\nB\nC", server_files=["A.ogg", "B.ogg", "C.ogg"], request_present=False
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)
    assert queue.files == ["A.ogg", "B.ogg"]

    queue.files = [name for name in queue.files if name != "A.ogg"]  # MPD consume
    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == ["C.ogg"]
    assert queue.files == ["B.ogg", "C.ogg"]


# --- добор из локальной библиотеки ----------------------------------------

def test_local_refill_names_lru_order(tmp_path) -> None:
    """Порядок LRU: без метки — по mtime; старые (малые ts) идут первыми."""
    music = Path(tmp_path) / "music"
    music.mkdir(parents=True, exist_ok=True)
    for name in ("A.ogg", "B.ogg", "C.ogg"):
        (music / name).write_bytes(b"x")
    os.utime(music / "C.ogg", (50, 50))
    history = {"A.ogg": 100.0, "B.ogg": 300.0}

    assert local_refill_names(music, [], history, 10) == ["C.ogg", "A.ogg", "B.ogg"]


def test_local_refill_names_excludes_queued_and_respects_limit(tmp_path) -> None:
    """Уже стоящие в очереди не предлагаем; ``limit`` соблюдается."""
    music = Path(tmp_path) / "music"
    music.mkdir(parents=True, exist_ok=True)
    for name in ("A.ogg", "B.ogg", "C.ogg"):
        (music / name).write_bytes(b"x")
    os.utime(music / "A.ogg", (10, 10))
    os.utime(music / "B.ogg", (20, 20))
    os.utime(music / "C.ogg", (30, 30))

    assert local_refill_names(music, ["A.ogg"], {}, 10) == ["B.ogg", "C.ogg"]
    assert local_refill_names(music, [], {}, 2) == ["A.ogg", "B.ogg"]


def test_local_refill_names_empty_library(tmp_path) -> None:
    """Пустая/отсутствующая библиотека → пустой список."""
    assert local_refill_names(Path(tmp_path) / "missing", [], {}, 3) == []
    empty = Path(tmp_path) / "empty"
    empty.mkdir()
    assert local_refill_names(empty, [], {}, 3) == []


def test_topup_refills_from_local_library_when_wave_empty(tmp_path) -> None:
    """Манифеста и серверных файлов нет — буфер добирается из библиотеки."""
    cfg = make_config(tmp_path, list_target=3)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    for name in ("A.ogg", "B.ogg", "C.ogg"):
        (music / name).write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="", server_files=[], request_present=False)
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert sorted(result["added"]) == ["A.ogg", "B.ogg", "C.ogg"]
    assert set(queue.files) == {"A.ogg", "B.ogg", "C.ogg"}
    _sig, titles, cursor, _stall = wave.read()
    assert titles == []
    assert cursor == 0  # курсор волны не двигаем


def test_topup_local_refill_disabled(tmp_path) -> None:
    """``local_refill=False``: при пустой волне и сервере ничего не добавляем."""
    cfg = make_config(tmp_path, list_target=3, local_refill=False)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    for name in ("A.ogg", "B.ogg", "C.ogg"):
        (music / name).write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="", server_files=[], request_present=False)
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert queue.files == []
    assert wave.read()[2] == 0


def test_topup_drains_when_queue_full(tmp_path) -> None:
    """Очередь полна: готовые файлы сервера сохраняются в библиотеку (не в очередь)."""
    cfg = make_config(tmp_path, list_target=1)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "In Queue.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    wave.set_wave("sig", ["In Queue", "Ready"])
    fetcher = StubFetcher(
        manifest="In Queue\nReady", server_files=["Ready.ogg"], request_present=False
    )
    queue = FakeQueue(files=["In Queue.ogg"])

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert result["drained"] == ["Ready.ogg"]
    assert queue.files == ["In Queue.ogg"]  # очередь не тронута
    assert (music / "Ready.ogg").is_file()  # файл спасён в библиотеку


def test_topup_remembers_known_after_download(tmp_path) -> None:
    """``known.txt`` = снимок ДИСКА: после удаления файла имя из push исчезает."""
    cfg = make_config(tmp_path, list_target=1)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="Solo", server_files=["Solo.ogg"], request_present=False)
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)

    # Выложен именно нормализованный снимок диска (файл скачан локально), v2.
    assert fetcher.known and fetcher.known[-1] == ["#v2", "solo"]
    # Персистентный known.json из order.py больше НЕ ведётся.
    assert library.load_known(library.known_path(cfg.paths.data_dir)) == []

    # Файл удаляем (проигран) и делаем такт — имя уходит из следующего снимка.
    (Path(cfg.paths.music_dir) / "Solo.ogg").unlink()
    top_up_tick(cfg, wave, fetcher, queue)
    assert fetcher.known[-1] == ["#v2"]


def test_topup_pushes_empty_known_when_disk_empty(tmp_path) -> None:
    """Пустой диск выкладывает ПУСТОЙ known.txt (удаления доходят до сервера)."""
    cfg = make_config(tmp_path, list_target=1)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="Missing", server_files=[], request_present=False)
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)

    assert fetcher.known == [["#v2"]]


def test_topup_pushes_known_only_on_change(tmp_path) -> None:
    """known.txt выкладывается только когда снимок диска изменился."""
    cfg = make_config(tmp_path, list_target=1)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Alpha.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(manifest="Alpha", server_files=[], request_present=False)
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)
    assert fetcher.known == [["#v2", "alpha"]]

    top_up_tick(cfg, wave, fetcher, queue)  # снимок не изменился — не пишем
    assert fetcher.known == [["#v2", "alpha"]]

    (music / "Beta.ogg").write_bytes(b"x")  # диск изменился — выкладываем заново
    top_up_tick(cfg, wave, fetcher, queue)
    assert fetcher.known == [["#v2", "alpha"], ["#v2", "alpha", "beta"]]


# --- диск-первый порядок новой волны (матч known в начале хвоста) ---------

def test_topup_new_wave_keeps_manifest_order(tmp_path) -> None:
    """Порядок манифеста — это порядок плейлиста: диск-совпадения НЕ переставляем."""
    cfg = make_config(tmp_path, list_target=3)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "On Disk.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Server Only\nOn Disk",
        server_files=["Server Only.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    # Порядок как в плейлисте: сначала серверный пункт, потом диск-совпадение.
    assert wave.read()[1] == ["Server Only", "On Disk"]
    assert result["added"] == ["Server Only.ogg", "On Disk.ogg"]
    assert queue.files == ["Server Only.ogg", "On Disk.ogg"]


def test_topup_no_local_match_keeps_manifest_order(tmp_path) -> None:
    """Без локальных совпадений порядок манифеста не меняется."""
    cfg = make_config(tmp_path, list_target=3)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="A\nB\nC",
        server_files=["A.ogg", "B.ogg", "C.ogg"],
        request_present=False,
    )
    queue = FakeQueue()

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert wave.read()[1] == ["A", "B", "C"]
    assert result["added"] == ["A.ogg", "B.ogg", "C.ogg"]


def test_topup_same_sig_keeps_order_and_cursor(tmp_path) -> None:
    """Неизменный ``sig``: порядок titles и курсор не «прыгают»."""
    cfg = make_config(tmp_path, list_target=3, stall=120.0)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "On Disk.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="Server Only\nOn Disk", server_files=[], request_present=False
    )
    queue = FakeQueue()

    top_up_tick(cfg, wave, fetcher, queue)
    _sig, titles1, cursor1, _stall = wave.read()
    assert titles1 == ["Server Only", "On Disk"]
    assert cursor1 == 2  # «Server Only» без файла пропущен, «On Disk» забран

    top_up_tick(cfg, wave, fetcher, queue)  # тот же sig
    _sig, titles2, cursor2, _stall = wave.read()
    assert titles2 == titles1
    assert cursor2 == cursor1  # курсор не сбросился и не «прыгнул»


def test_later_file_exists_counts_local_names() -> None:
    """``_later_file_exists`` учитывает совпадения в локальной библиотеке."""
    titles = ["Promise", "On Disk", "Also Disk"]

    assert _later_file_exists(titles, 0, [], []) is False
    assert _later_file_exists(titles, 0, [], ["On Disk.ogg"]) is True
    assert _later_file_exists(titles, 0, ["Also Disk.ogg"], []) is True
    # пункт ПОСЛЕ курсора: сам курсор не считается
    assert _later_file_exists(["On Disk"], 0, [], ["On Disk.ogg"]) is False


def test_topup_full_queue_keeps_cursor_and_adds_nothing(tmp_path) -> None:
    """Очередь полна (need<=0): в очередь ничего не добавляем, курсор не двигаем."""
    cfg = make_config(tmp_path, list_target=1)
    wave = WaveState(tmp_path / "wave_state.json")
    fetcher = StubFetcher(
        manifest="A\nB", server_files=["A.ogg", "B.ogg"], request_present=False
    )
    queue = FakeQueue(files=["A.ogg"])  # очередь заполнена до list_target

    result = top_up_tick(cfg, wave, fetcher, queue)

    assert result["added"] == []
    assert wave.read()[2] == 0  # курсор волны не сдвинулся
    assert queue.files == ["A.ogg"]


def test_wave_payload_hides_track_already_queued(tmp_path) -> None:
    """Хвост НЕ дублирует пункт, чей файл уже стоит в очереди MPD."""
    cfg = make_config(tmp_path)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "On Disk.ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "wave_state.json")
    wave.set_wave("s", ["On Disk"])

    # Без очереди пункт виден в хвосте (файл есть на диске).
    assert wave_payload(cfg, wave) == [{"title": "On Disk", "source": "disk"}]
    # Тот же файл уже в очереди — серая строка «с диска» не нужна.
    assert wave_payload(cfg, wave, queue_names=["On Disk.ogg"]) == []


# --- ручки очереди MPD (RadioController) ---------------------------------

def test_clear_pending_trims_to_playing_plus_one() -> None:
    """Смена волны: остаются играющий трек и один следом, прочее удаляется."""
    ctrl = RadioController(Config())
    ctrl.mpd = CtrlMPD(["a.ogg", "b.ogg", "c.ogg", "d.ogg"], playing=1)

    removed = ctrl.clear_pending()

    assert removed == 2
    assert ctrl.mpd.files == ["b.ogg", "c.ogg"]


def test_clear_pending_empties_when_stopped() -> None:
    """Ничего не играет — очередь очищается полностью."""
    ctrl = RadioController(Config())
    ctrl.mpd = CtrlMPD(["a.ogg", "b.ogg"], playing=None)

    removed = ctrl.clear_pending()

    assert removed == 2
    assert ctrl.mpd.files == []


def test_add_local_appends_without_duplicates() -> None:
    """``add_local`` дописывает в конец и не дублирует уже стоящий трек."""
    ctrl = RadioController(Config())
    ctrl.mpd = CtrlMPD(["a.ogg"], playing=0)

    assert ctrl.add_local("b.ogg") is True
    assert ctrl.add_local("a.ogg") is False
    assert ctrl.mpd.files == ["a.ogg", "b.ogg"]


def test_queue_files_excludes_streams() -> None:
    """``queue_files`` отдаёт только непотоковые имена очереди."""
    ctrl = RadioController(Config())
    ctrl.mpd = CtrlMPD(["a.ogg"], playing=0)
    ctrl.mpd.files = ["a.ogg", "http://stream.example/x", "b.ogg"]

    assert ctrl.queue_files() == ["a.ogg", "b.ogg"]
