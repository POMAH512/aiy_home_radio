"""Загрузка файла в «Мой плейлист»: потоковая запись и лимит размера.

Проверяем оба уровня: менеджер плейлиста (``add_stream``) и веб-маршрут
``POST /api/playlist`` (413 на превышение ``MAX_CONTENT_LENGTH``).
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from radio import webapp as webapp_mod
from radio.config import Config, PathsConfig
from radio.playlist import (
    MAX_UPLOAD_BYTES,
    PlaylistError,
    PlaylistManager,
)


class BrokenStream:
    """Поток, который отдаёт блоки и рвётся посередине записи."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read(self, _size: int = -1) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        raise OSError("обрыв соединения при загрузке")


def _parts(directory: Path):
    """Незавершённые ``.part`` (включая скрытые имена ``.<file>.*.part``)."""
    if not directory.is_dir():
        return []
    return [path for path in directory.iterdir() if path.name.endswith(".part")]


def _manager(tmp_path: Path) -> PlaylistManager:
    return PlaylistManager(tmp_path / "music")


# --- PlaylistManager.add_stream -------------------------------------------


def test_add_stream_writes_file_without_part(tmp_path) -> None:
    manager = _manager(tmp_path)
    payload = b"ID3" + b"x" * 4096

    target = manager.add_stream("song.mp3", io.BytesIO(payload))

    assert target == manager.music_dir / "song.mp3"
    assert target.read_bytes() == payload
    assert manager.names() == ["song.mp3"]
    assert _parts(manager.music_dir) == []


def test_add_stream_rejects_unknown_extension_before_write(tmp_path) -> None:
    manager = _manager(tmp_path)

    with pytest.raises(PlaylistError):
        manager.add_stream("notes.txt", io.BytesIO(b"data"))

    assert not manager.music_dir.exists() or list(manager.music_dir.iterdir()) == []


def test_add_stream_rejects_oversize_and_removes_part(tmp_path) -> None:
    manager = _manager(tmp_path)

    with pytest.raises(PlaylistError):
        manager.add_stream("big.mp3", io.BytesIO(b"x" * 11), max_bytes=10)

    assert not (manager.music_dir / "big.mp3").exists()
    assert _parts(manager.music_dir) == []
    assert manager.names() == []


def test_add_stream_interruption_removes_part(tmp_path) -> None:
    manager = _manager(tmp_path)
    stream = BrokenStream([b"a" * 10, b"b" * 10])

    with pytest.raises(OSError):
        manager.add_stream("broken.ogg", stream)

    assert not (manager.music_dir / "broken.ogg").exists()
    assert _parts(manager.music_dir) == []


def test_add_bytes_still_works(tmp_path) -> None:
    manager = _manager(tmp_path)
    target = manager.add_bytes("voice.wav", b"RIFF")

    assert target.read_bytes() == b"RIFF"
    assert _parts(manager.music_dir) == []


def test_default_limit_is_256_mib() -> None:
    assert MAX_UPLOAD_BYTES == 256 * 1024 * 1024


# --- Flask: POST /api/playlist --------------------------------------------


def _app(tmp_path: Path):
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
    return webapp_mod.create_app(cfg), cfg


def test_upload_endpoint_saves_file(tmp_path) -> None:
    app, cfg = _app(tmp_path)
    client = app.test_client()

    response = client.post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"mp3-payload"), "track.mp3")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "name": "track.mp3"}
    target = cfg.paths.music_dir / "track.mp3"
    assert target.read_bytes() == b"mp3-payload"
    assert _parts(cfg.paths.music_dir) == []


def test_upload_endpoint_rejects_bad_extension(tmp_path) -> None:
    app, cfg = _app(tmp_path)
    client = app.test_client()

    response = client.post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"script"), "track.sh")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert "Неподдерживаемый формат" in response.get_json()["error"]
    assert not cfg.paths.music_dir.exists() or list(cfg.paths.music_dir.iterdir()) == []


def test_upload_endpoint_too_large_returns_json_413(tmp_path) -> None:
    app, cfg = _app(tmp_path)
    app.config["MAX_CONTENT_LENGTH"] = 1024  # не шлём реальные 256 МиБ в тесте
    client = app.test_client()

    response = client.post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"x" * 4096), "huge.mp3")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 413
    body = response.get_json()
    assert body["ok"] is False
    assert "слишком большой" in body["error"]
    # Тело отклонено ДО маршрута: файла и .part нет.
    assert not cfg.paths.music_dir.exists() or list(cfg.paths.music_dir.iterdir()) == []
