"""Тесты локальной библиотеки: история прослушиваний и LRU-вытеснение."""

from __future__ import annotations

import os
from pathlib import Path

from radio import library


def _touch(directory: Path, name: str, mtime: float | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_history_roundtrip(tmp_path) -> None:
    """История сохраняется и читается."""
    path = library.history_path(tmp_path)
    assert library.load_play_history(path) == {}

    library.mark_played(path, "a.ogg", ts=100.0)
    library.mark_played(path, "b.ogg", ts=200.0)

    assert library.load_play_history(path) == {"a.ogg": 100.0, "b.ogg": 200.0}


def test_mark_played_uses_basename(tmp_path) -> None:
    """Помечается именно имя файла, а не путь."""
    path = library.history_path(tmp_path)
    library.mark_played(path, "some/dir/track.ogg", ts=5.0)
    assert library.load_play_history(path) == {"track.ogg": 5.0}


def test_missing_and_corrupt_history(tmp_path) -> None:
    """Отсутствие/битый файл истории не ломают логику."""
    path = library.history_path(tmp_path)
    assert library.load_play_history(path) == {}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ это не json", encoding="utf-8")
    assert library.load_play_history(path) == {}


def test_evict_noop_under_limit(tmp_path) -> None:
    """Пока файлов <= buffer_size — ничего не вытесняется."""
    directory = tmp_path / "music"
    _touch(directory, "a.ogg")
    assert library.evict_to_fit(directory, 5, {}) == []


def test_evict_audio_only(tmp_path) -> None:
    """Вытесняются только аудиофайлы (обложки не трогаем)."""
    directory = tmp_path / "music"
    _touch(directory, "a.ogg")
    _touch(directory, "cover.jpg")
    assert library.evict_to_fit(directory, 10, {}) == []


def test_evict_lru_by_history(tmp_path) -> None:
    """Вытесняется трек с самым старым временем прослушивания."""
    directory = tmp_path / "music"
    for name in ("a.ogg", "b.ogg", "c.ogg"):
        _touch(directory, name)
    history = {"a.ogg": 300.0, "b.ogg": 100.0, "c.ogg": 200.0}

    removed = library.evict_to_fit(directory, 2, history)

    assert removed == ["b.ogg"]
    assert sorted(p.name for p in directory.iterdir()) == ["a.ogg", "c.ogg"]


def test_evict_uses_mtime_without_history(tmp_path) -> None:
    """Без истории ключ вытеснения — время изменения файла."""
    directory = tmp_path / "music"
    _touch(directory, "old.ogg", mtime=1000.0)
    _touch(directory, "new.ogg", mtime=2000.0)

    removed = library.evict_to_fit(directory, 1, {})

    assert removed == ["old.ogg"]


def test_never_played_recent_not_evicted(tmp_path) -> None:
    """Свежий (по mtime) трек без истории выживает, старый игранный — нет."""
    directory = tmp_path / "music"
    _touch(directory, "played.ogg", mtime=5000.0)
    _touch(directory, "fresh.ogg", mtime=4000.0)

    removed = library.evict_to_fit(directory, 1, {"played.ogg": 100.0})

    assert removed == ["played.ogg"]
    assert (directory / "fresh.ogg").exists()


# --- персистентный «известный» список (known.json) -----------------------

def test_known_roundtrip_and_dedupe(tmp_path) -> None:
    """«Известные» названия сохраняются, дубликаты и сортировка — как надо."""
    path = library.known_path(tmp_path)
    assert library.load_known(path) == []

    library.add_known(path, "kino gruppa krovi")
    library.add_known(path, "dolphin vesna")
    library.add_known(path, "kino gruppa krovi")  # дубль

    assert library.load_known(path) == ["dolphin vesna", "kino gruppa krovi"]


def test_known_survives_file_deletion(tmp_path) -> None:
    """Имя остаётся в списке даже после удаления файла (дедуп на сервере)."""
    path = library.known_path(tmp_path)
    file = _touch(tmp_path / "music", "track.ogg")
    library.add_known(path, "track")

    file.unlink()

    assert library.load_known(path) == ["track"]


def test_known_missing_or_corrupt(tmp_path) -> None:
    """Отсутствие/битый файл «известных» не ломают логику."""
    path = library.known_path(tmp_path)
    assert library.load_known(path) == []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("не json", encoding="utf-8")
    assert library.load_known(path) == []
