"""Тесты волны/библиотеки «Моего плейлиста» (без сети)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from radio import order as order_module
from radio import wave_store
from radio.order import (
    disk_known_titles,
    is_error_manifest,
    local_audio_names,
    manifest_from_text,
    match_library,
    place_order_now,
    playable_tail,
    submit_order,
    sync_tick,
    titles_with_local_names,
    top_up_tick,
    wave_payload,
)
from radio.wave import WaveState


def make_config(tmp_path, buffer_size=500, wave_size=6, stall=120.0, delete=True):
    """Минимальный конфиг (duck-typed) для order.sync_tick."""
    return SimpleNamespace(
        paths=SimpleNamespace(
            music_dir=Path(tmp_path) / "music",
            data_dir=Path(tmp_path) / "data",
        ),
        youtubot=SimpleNamespace(
            buffer_size=buffer_size,
            wave_size=wave_size,
            wave_stall_seconds=stall,
            pending_seconds=300.0,
            delete_remote_after_download=delete,
            request_filename="request.txt",
        ),
    )


class StubFetcher:
    """Заглушка YtFetcher: манифест, серверные файлы и request.txt (без сети)."""

    def __init__(self, manifest="", server_files=None, request_present=True):
        self._manifest = manifest
        self._server = list(server_files or [])
        self._request = request_present
        self.downloaded = []
        self.deleted = []
        self.requested = None
        self.known = []

    def request(self, query, known_titles=None):
        self.requested = (query, list(known_titles or []))
        self._request = True

    def write_known(self, names):
        self.known.append(list(names))

    def list_remote_media(self):
        return list(self._server)

    def read_playlist_raw(self):
        return self._manifest

    def remote_exists(self, name):
        return self._request

    def download(self, filename, local_dir):
        target = Path(local_dir) / Path(filename).name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        self.downloaded.append(filename)
        if filename in self._server:
            self._server.remove(filename)
        return target

    def delete_remote(self, filename):
        self.deleted.append(filename)
        if filename in self._server:
            self._server.remove(filename)


class StubPlaylist:
    def __init__(self, names):
        self._names = names

    def list_tracks(self):
        return [Path(n) for n in self._names]


class StubController:
    """Мини-контроллер для ``place_order_now`` (без MPD)."""

    def __init__(self, names=None):
        self.playlist = StubPlaylist(list(names or []))
        self._files = []
        self.added = []

    def clear_pending(self):
        pass

    def queue_files(self):
        return list(self._files)

    def add_local(self, name):
        base = Path(name).name
        self._files.append(base)
        self.added.append(base)
        return True


class _TopQueue:
    """Мини-очередь для ``top_up_tick`` (без MPD)."""

    def __init__(self):
        self.files = []

    def queue_files(self):
        return list(self.files)

    def add_local(self, name):
        base = Path(name).name
        if base in self.files:
            return False
        self.files.append(base)
        return True

    def after_download(self):
        pass


def _write_history(cfg, mapping) -> None:
    path = Path(cfg.paths.data_dir) / "play_history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping), encoding="utf-8")


def _make_file(cfg, name, mtime=None) -> Path:
    directory = Path(cfg.paths.music_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _names(cfg):
    return sorted(p.name for p in Path(cfg.paths.music_dir).iterdir())


# --- манифест -------------------------------------------------------------

def test_manifest_parsing_and_error() -> None:
    """Разбор манифеста, ветка ошибки и ограничение размера."""
    _sig, titles = manifest_from_text("A\nB\n\nC\n", 0)
    assert titles == ["A", "B", "C"]
    assert is_error_manifest("НЕ НАЙДЕНО: ничего не найдено")
    assert manifest_from_text("НЕ НАЙДЕНО", 6)[1] == []
    assert manifest_from_text("", 6)[1] == []
    assert manifest_from_text("a\nb\nc", 2)[1] == ["a", "b"]


# --- пополнение библиотеки ------------------------------------------------

def test_replenish_appends_all_resolved(tmp_path) -> None:
    """Забираются ВСЕ доступные пункты волны в порядке манифеста (без лимита)."""
    cfg = make_config(tmp_path, buffer_size=500)
    wave = WaveState(tmp_path / "wave_state.json")
    manifest = "Track One\nTrack Two\nTrack Three\nTrack Four\nTrack Five\nTrack Six"
    server = [f"{t}.ogg" for t in manifest.splitlines()]
    fetcher = StubFetcher(manifest=manifest, server_files=server, request_present=True)

    result = sync_tick(cfg, wave, fetcher, max_files=0)

    assert result["added"] == [f"{t}.ogg" for t in manifest.splitlines()]
    assert result["new_wave"] is True
    assert result["pending"] is False
    assert wave.read()[2] == 6
    assert wave.remaining() == []
    assert set(fetcher.deleted) == set(result["added"])


def test_sync_tick_caps_downloads_per_tick(tmp_path, monkeypatch) -> None:
    """За такт скачивается не больше ``max_files``; хвост остаётся на потом."""
    monkeypatch.setattr(order_module.time, "sleep", lambda _s: None)
    cfg = make_config(tmp_path, buffer_size=500)
    wave = WaveState(tmp_path / "wave_state.json")
    manifest = "A\nB\nC\nD\nE"
    server = [f"{t}.ogg" for t in manifest.splitlines()]
    fetcher = StubFetcher(manifest=manifest, server_files=server, request_present=False)

    first = sync_tick(cfg, wave, fetcher, max_files=2)

    assert first["added"] == ["A.ogg", "B.ogg"]
    assert wave.read()[2] == 2
    assert wave.remaining() == ["C", "D", "E"]

    # Следующий такт продолжает с курсора — ещё порция, и т.д.
    second = sync_tick(cfg, wave, fetcher, max_files=2)
    assert second["added"] == ["C.ogg", "D.ogg"]
    assert wave.remaining() == ["E"]


def test_sync_tick_default_batch_size(tmp_path, monkeypatch) -> None:
    """Без явного ``max_files`` действует небольшой лимит по умолчанию (2)."""
    monkeypatch.setattr(order_module.time, "sleep", lambda _s: None)
    cfg = make_config(tmp_path, buffer_size=500)
    wave = WaveState(tmp_path / "wave_state.json")
    manifest = "A\nB\nC"
    server = [f"{t}.ogg" for t in manifest.splitlines()]
    fetcher = StubFetcher(manifest=manifest, server_files=server, request_present=False)

    result = sync_tick(cfg, wave, fetcher)

    assert result["added"] == ["A.ogg", "B.ogg"]
    assert wave.remaining() == ["C"]


def test_library_grows_across_waves(tmp_path) -> None:
    """Библиотека накапливается от волны к волне."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")

    sync_tick(cfg, wave, StubFetcher(manifest="A\nB", server_files=["A.ogg", "B.ogg"]))
    sync_tick(cfg, wave, StubFetcher(manifest="C\nD", server_files=["C.ogg", "D.ogg"]))

    assert _names(cfg) == ["A.ogg", "B.ogg", "C.ogg", "D.ogg"]


def test_wave_tail_is_remaining(tmp_path) -> None:
    """Хвост волны — незабранные пункты (что ещё не приехало)."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    fetcher = StubFetcher(manifest="A\nB\nC", server_files=["A.ogg", "B.ogg"])

    result = sync_tick(cfg, wave, fetcher)

    assert result["added"] == ["A.ogg", "B.ogg"]
    assert wave.remaining() == ["C"]
    # Хвост показывает только то, для чего файл реально есть на сервере.
    wave.set_available(["C.ogg"])
    assert wave_payload(cfg, wave) == [{"title": "C", "source": "server"}]


# --- LRU-вытеснение -------------------------------------------------------

def test_evict_lru_when_exceeding_buffer(tmp_path) -> None:
    """При превышении buffer_size вытесняется самый давно использованный."""
    cfg = make_config(tmp_path, buffer_size=2)
    _make_file(cfg, "Old A.ogg")
    _make_file(cfg, "Old B.ogg")
    _write_history(cfg, {"Old A.ogg": 100.0, "Old B.ogg": 200.0})
    wave = WaveState(tmp_path / "ws.json")

    result = sync_tick(cfg, wave, StubFetcher(manifest="New", server_files=["New.ogg"]))

    assert result["added"] == ["New.ogg"]
    assert _names(cfg) == ["New.ogg", "Old B.ogg"]  # Old A (LRU) вытеснен


def test_never_played_recent_not_evicted(tmp_path) -> None:
    """Свежий (по mtime) трек без истории не вытесняется раньше старого игранного."""
    cfg = make_config(tmp_path, buffer_size=2)
    _make_file(cfg, "Played Old.ogg")
    _make_file(cfg, "Fresh.ogg")  # mtime = сейчас
    _write_history(cfg, {"Played Old.ogg": 100.0})
    wave = WaveState(tmp_path / "ws.json")

    sync_tick(cfg, wave, StubFetcher(manifest="New", server_files=["New.ogg"]))

    names = _names(cfg)
    assert "Played Old.ogg" not in names
    assert "Fresh.ogg" in names and "New.ogg" in names


# --- stall (не зависаем) --------------------------------------------------

def test_stall_timeout_skips_unavailable_item(tmp_path) -> None:
    """Недоступный пункт после таймаута пропускается."""
    cfg = make_config(tmp_path, stall=120.0)
    wave = WaveState(tmp_path / "ws.json")
    manifest = "Missing\nPresent"
    sig, titles = manifest_from_text(manifest, 6)
    wave.set_wave(sig, titles)
    wave.set_stall(time.time() - 999)

    result = sync_tick(cfg, wave, StubFetcher(manifest=manifest, server_files=["Present.ogg"]))

    assert result["added"] == ["Present.ogg"]
    assert wave.read()[2] == 2


def test_unavailable_item_waits_then_skips(tmp_path) -> None:
    """Первый такт ставит stall; после таймаута пункт пропускается."""
    cfg = make_config(tmp_path, stall=120.0)
    wave = WaveState(tmp_path / "ws.json")
    manifest = "Missing"
    sig, titles = manifest_from_text(manifest, 6)
    wave.set_wave(sig, titles)
    fetcher = StubFetcher(manifest=manifest, server_files=[])

    first = sync_tick(cfg, wave, fetcher)
    assert first["added"] == []
    _sig, _t, cursor, stall = wave.read()
    assert cursor == 0 and stall is not None

    wave.set_stall(time.time() - 999)
    sync_tick(cfg, wave, fetcher)
    assert wave.read()[2] == 1


# --- хвост волны ----------------------------------------------------------

def test_wave_payload_sources(tmp_path) -> None:
    """Хвост волны: source disk при локальном совпадении, иначе server."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("s", ["Alpha", "Beta"])
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True)
    (music / "Beta.ogg").write_bytes(b"x")
    wave.set_available(["Alpha.ogg"])  # на сервере реально есть только Alpha

    assert wave_payload(cfg, wave) == [
        {"title": "Alpha", "source": "server"},
        {"title": "Beta", "source": "disk"},
    ]


def test_wave_payload_hides_titles_without_files(tmp_path) -> None:
    """Пункты-обещания без файла (на сервере только .jpg) в хвост не попадают."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    # В канале сервера лежит только превью .jpg — аудиофайлов нет.
    fetcher = StubFetcher(
        manifest="Alpha\nBeta", server_files=["Alpha.jpg"], request_present=False
    )

    top_up_tick(cfg, wave, fetcher, _TopQueue())

    assert wave.available() == []  # .jpg не считается серверным аудио
    assert wave_payload(cfg, wave) == []


def test_wave_payload_keeps_local_titles(tmp_path) -> None:
    """Локальный файл без серверного листинга всё равно показывается как disk."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("s", ["Alpha"])
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True)
    (music / "Alpha.ogg").write_bytes(b"x")

    assert wave_payload(cfg, wave) == [{"title": "Alpha", "source": "disk"}]


def test_wave_payload_disk_first_and_dedup(tmp_path) -> None:
    """Хвост диск-первый (порядок titles) и не дублирует трек из очереди."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("s", ["On Disk", "Server Only"])  # порядок уже диск-первый
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True)
    (music / "On Disk.ogg").write_bytes(b"x")
    wave.set_available(["Server Only.ogg"])

    assert wave_payload(cfg, wave) == [
        {"title": "On Disk", "source": "disk"},
        {"title": "Server Only", "source": "server"},
    ]
    # Диск-трек уже в очереди — остаётся только серверный пункт.
    assert wave_payload(cfg, wave, queue_names=["On Disk.ogg"]) == [
        {"title": "Server Only", "source": "server"}
    ]


def test_titles_with_local_names_uses_hint(tmp_path) -> None:
    """Подсказка-норма → в плейлисте настоящее имя файла, порядок не меняется."""
    titles = ["Grigory Leps - Waterfall", "Fresh Song", "Kino - Gruppa Krovi"]
    hints = {
        "grigory leps waterfall": "григорий лепс водопадом",
        "kino gruppa krovi": "кино группа крови",
    }
    local = ["Григорий Лепс - Водопадом.ogg", "Кино - Группа крови.ogg"]

    assert titles_with_local_names(titles, hints, local) == [
        "Григорий Лепс - Водопадом",
        "Fresh Song",
        "Кино - Группа крови",
    ]


def test_titles_with_local_names_missing_file_keeps_title(tmp_path) -> None:
    """Файла по подсказке нет — оставляем имя из манифеста (пункт пропустится)."""
    titles = ["Grigory Leps - Waterfall"]

    assert titles_with_local_names(
        titles, {"grigory leps waterfall": "нет такого"}, []
    ) == titles


def test_playable_tail_counts_only_resolvable(tmp_path) -> None:
    """``playable_tail`` считает только пункты, для которых реально есть файл."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("s", ["Alpha", "Beta", "Gamma"])
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True)
    (music / "Beta.ogg").write_bytes(b"x")

    tail = playable_tail(wave, ["Alpha.ogg"], local_audio_names(music))

    # Alpha — с сервера, Beta — с диска; Gamma — обещание без файла (не считается).
    assert tail == ["Alpha", "Beta"]


def test_playable_tail_respects_cursor(tmp_path) -> None:
    """``playable_tail`` смотрит от текущего курсора, а не с начала волны."""
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("s", ["Alpha", "Beta"])
    wave.advance(1)

    assert playable_tail(wave, ["Alpha.ogg", "Beta.ogg"], []) == ["Beta"]


# --- known.txt (вся библиотека) -------------------------------------------

def test_disk_known_titles_matches_local_files(tmp_path) -> None:
    """``disk_known_titles`` — нормализованные имена аудио, лежащих на диске."""
    cfg = make_config(tmp_path)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Kino - Gruppa Krovi (Official Video).ogg").write_bytes(b"x")
    (music / "Dolphin - Vesna.ogg").write_bytes(b"x")
    (music / "cover.jpg").write_bytes(b"x")  # не аудио — игнорируется

    assert sorted(disk_known_titles(music)) == ["dolphin vesna", "kino gruppa krovi"]


def test_place_order_pushes_v2_known_before_request(tmp_path) -> None:
    """Перед ``request.txt`` сервер получает снимок диска v2 (маркер ``#v2``).

    Регресс 10.11.2026: заказ выкладывал ``known.txt`` БЕЗ маркера (список
    очереди), сервер отвечал манифестом v1 — дедуп по ``video_id`` при заказах
    не работал.
    """
    cfg = make_config(tmp_path)
    music = Path(cfg.paths.music_dir)
    music.mkdir(parents=True, exist_ok=True)
    (music / "Kino - Gruppa Krovi (Official Video).ogg").write_bytes(b"x")
    wave = WaveState(tmp_path / "ws.json")
    fetcher = StubFetcher()
    controller = StubController(["Kino - Gruppa Krovi (Official Video).ogg"])

    queued = place_order_now(cfg, controller, wave, fetcher, "Kino")

    assert queued == ["Kino - Gruppa Krovi (Official Video).ogg"]  # локальное совпадение
    assert fetcher.known and fetcher.known[-1][0] == "#v2"
    assert "kino gruppa krovi" in fetcher.known[-1]
    assert fetcher.requested is not None
    assert fetcher.requested[0] == "Kino"
    assert wave.is_pending() is True


# --- pending --------------------------------------------------------------

def test_submit_order_sets_pending(tmp_path) -> None:
    """Заказ отправляет запрос и поднимает флаг ожидания."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    fetcher = StubFetcher()

    submit_order(wave, fetcher, "  Дельфин  ", cfg.youtubot.pending_seconds)

    assert wave.is_pending() is True
    assert fetcher.requested is not None
    assert fetcher.requested[0] == "Дельфин"
    assert fetcher.requested[1] == []  # known.txt пишет place_order_now, не submit_order


def test_submit_order_empty_raises(tmp_path) -> None:
    """Пустой запрос отклоняется и pending не поднимается."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    fetcher = StubFetcher()
    with pytest.raises(ValueError):
        submit_order(wave, fetcher, "   ", cfg.youtubot.pending_seconds)
    assert wave.is_pending() is False
    assert fetcher.requested is None


# --- ЗАЛИПШИЙ СПИННЕР (регресс) ------------------------------------------

def test_stuck_spinner_cleared_by_new_manifest(tmp_path) -> None:
    """(a) Новый манифест с пунктами снимает залипший pending."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_wave("old-sig", ["old"])
    wave.set_pending(True, ttl=1000.0)

    fetcher = StubFetcher(
        manifest="New One\nNew Two",
        server_files=["New One.ogg", "New Two.ogg"],
        request_present=True,
    )
    result = sync_tick(cfg, wave, fetcher)

    assert result["new_wave"] is True
    assert result["pending"] is False


def test_stuck_spinner_cleared_when_request_gone(tmp_path) -> None:
    """(c) Исчез request.txt — снимаем pending (даже при пустом манифесте)."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    wave.set_pending(True, ttl=1000.0)

    result = sync_tick(cfg, wave, StubFetcher(manifest="", server_files=[], request_present=False))

    assert result["pending"] is False


def test_stuck_spinner_cleared_by_ttl(tmp_path, monkeypatch) -> None:
    """(d) TTL гарантированно снимает pending."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(wave_store.time, "time", lambda: clock["t"])
    wave = WaveState(tmp_path / "ws.json")
    wave.set_pending(True, ttl=300.0)
    assert wave.is_pending() is True
    clock["t"] += 301
    assert wave.is_pending() is False


def test_pending_cleared_when_tracks_added(tmp_path) -> None:
    """(b) Добавление треков снимает pending даже без смены волны."""
    cfg = make_config(tmp_path)
    wave = WaveState(tmp_path / "ws.json")
    manifest = "Solo"
    sig, titles = manifest_from_text(manifest, 6)
    wave.set_wave(sig, titles)
    wave.set_pending(True, ttl=1000.0)

    result = sync_tick(cfg, wave, StubFetcher(manifest=manifest, server_files=["Solo.ogg"]))

    assert result["added"] == ["Solo.ogg"]
    assert result["new_wave"] is False
    assert result["pending"] is False


def test_server_request_pending_size_aware() -> None:
    """Пустой request.txt считается уже съеденным (размер учитывается)."""
    from radio.yt_fetcher import server_request_pending

    class WithPending:
        def request_pending(self):
            return True

    class Empty:
        def request_pending(self):
            return False

    class Legacy:
        def remote_exists(self, name):
            return True

    assert server_request_pending(WithPending(), "request.txt") is True
    assert server_request_pending(Empty(), "request.txt") is False
    assert server_request_pending(Legacy(), "request.txt") is True


# --- match_library: слитный запрос «ак47» должен находить трек ---------------

def test_match_library_slitted_digits_matches() -> None:
    """Регресс 01.11.2026: «ак47 александр» не находил трек -> заказ уходил
    в случайную серверную волну. Разрез «буквы|цифры» чинит это."""
    names = [
        "АК-47 & Триагрутрика - Александр (2022).ogg",
        "АК-47 & Триагрутрика - Картель (2022).ogg",
    ]
    assert match_library("ак47 александр", names) == [names[0]]


def test_match_library_spaced_query_still_works() -> None:
    names = ["АК-47 & Триагрутрика - Александр (2022).ogg"]
    assert match_library("ак 47 александр", names) == names
    assert match_library("АК-47 Александр", names) == names


def test_match_library_respects_limit_and_non_audio() -> None:
    names = [
        "АК-47 - Альбом.ogg",
        "АК-47 - Альбом.jpg",
        "АК-47 - Другой.mp3",
    ]
    assert match_library("ак47", names) == [names[0], names[2]]
    assert match_library("ак47", names, limit=1) == [names[0]]
    assert match_library("ак47", ["заметка.txt"]) == []
