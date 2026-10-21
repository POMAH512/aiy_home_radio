"""Загрузка файла в «Мой плейлист»: потоковая запись и лимит размера.

Проверяем менеджер плейлиста (``add_stream``); сценарии веб-маршрута
``POST /api/playlist`` (успех/расширение/413/traversal) — в
``tests/test_webapp_routes.py``.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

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
