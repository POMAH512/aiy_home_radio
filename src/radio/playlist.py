"""Локальный «Мой плейлист»: каталог музыки, добавление и удаление треков.

Каталог задаётся через ``config.paths.music_dir``. Имена файлов защищены от
выхода за пределы каталога (path traversal).
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, Iterable, List, Optional

log = logging.getLogger(__name__)

#: Поддерживаемые расширения аудио.
AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".ogg", ".oga", ".opus", ".wav", ".flac", ".m4a", ".aac"}
)

#: Жёсткий предел размера загружаемого файла, байт (256 МиБ).
#: Тот же предел выставляется как ``MAX_CONTENT_LENGTH`` Flask (см. webapp).
MAX_UPLOAD_BYTES = 256 * 1024 * 1024

#: Размер блока потоковой записи загрузки, байт (1 МиБ).
UPLOAD_CHUNK_SIZE = 1024 * 1024


class PlaylistError(Exception):
    """Ошибка работы с локальным плейлистом."""


class PlaylistManager:
    """Управление каталогом локальной музыки."""

    def __init__(self, music_dir: Path) -> None:
        self.music_dir = Path(music_dir)

    def ensure_dir(self) -> Path:
        """Создаёт каталог музыки при необходимости."""
        self.music_dir.mkdir(parents=True, exist_ok=True)
        return self.music_dir

    def _safe_path(self, name: str) -> Path:
        """Возвращает безопасный путь внутри каталога музыки."""
        candidate = Path(str(name)).name
        if not candidate or candidate in {".", ".."}:
            raise PlaylistError(f"Недопустимое имя файла: {name!r}")
        return self.music_dir / candidate

    def list_tracks(self) -> List[Path]:
        """Отсортированный список аудиофайлов плейлиста."""
        if not self.music_dir.is_dir():
            return []
        tracks = [
            path
            for path in self.music_dir.iterdir()
            if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
        ]
        return sorted(tracks, key=lambda p: p.name.lower())

    def names(self) -> List[str]:
        """Имена треков плейлиста."""
        return [path.name for path in self.list_tracks()]

    def exists(self, name: str) -> bool:
        """Есть ли трек с таким именем."""
        return self._safe_path(name).is_file()

    def add_file(self, source: Path) -> Path:
        """Копирует существующий файл в плейлист, возвращает итоговый путь."""
        source = Path(source)
        if not source.is_file():
            raise PlaylistError(f"Исходный файл не найден: {source}")
        if source.suffix.lower() not in AUDIO_EXTENSIONS:
            raise PlaylistError(f"Неподдерживаемый формат: {source.suffix}")
        self.ensure_dir()
        target = self._safe_path(source.name)
        shutil.copy2(source, target)
        return target

    def add_bytes(self, filename: str, data: bytes) -> Path:
        """Сохраняет загруженный из веб-формы файл в плейлист.

        Оставлено для совместимости: ``bytes`` целиком уже в памяти, поэтому
        веб-загрузка использует :meth:`add_stream` (потоковая запись).
        """
        return self.add_stream(filename, io.BytesIO(data))

    def add_stream(
        self,
        filename: str,
        stream: BinaryIO,
        max_bytes: int = MAX_UPLOAD_BYTES,
    ) -> Path:
        """Потоково сохраняет загруженный файл в плейлист.

        Расширение проверяется ДО записи (белый список
        :data:`AUDIO_EXTENSIONS`). Данные пишутся блоками
        :data:`UPLOAD_CHUNK_SIZE` во временный ``.part`` рядом с целевым
        файлом; готовый файл публикуется через :func:`os.replace`. При
        превышении ``max_bytes``, ошибке чтения/записи или прерывании
        ``.part`` удаляется, а целевой файл не появляется.

        :raises PlaylistError: недопустимое имя/расширение, превышение размера.
        """
        target = self._safe_path(filename)
        if target.suffix.lower() not in AUDIO_EXTENSIONS:
            raise PlaylistError(f"Неподдерживаемый формат: {target.suffix}")
        self.ensure_dir()

        limit = int(max_bytes)
        handle, part_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".part", dir=str(self.music_dir)
        )
        part = Path(part_name)
        written = 0
        try:
            with os.fdopen(handle, "wb") as out:
                while True:
                    chunk = stream.read(UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > limit:
                        raise PlaylistError(
                            f"Файл слишком большой (предел {limit} байт)"
                        )
                    out.write(chunk)
            os.replace(part, target)
        except BaseException:
            # Недописанный файл не должен попасть в плейлист и остаться на диске.
            try:
                part.unlink(missing_ok=True)
            except OSError as exc:  # noqa: BLE001 - уборка не заслоняет причину
                log.warning("Не удалось удалить недописанный файл %s: %s", part, exc)
            raise
        return target

    def remove(self, name: str) -> bool:
        """Удаляет трек; возвращает ``True``, если файл был удалён."""
        target = self._safe_path(name)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise PlaylistError(f"Не удалось удалить {name}: {exc}") from exc

    def as_mpd_paths(self, names: Optional[Iterable[str]] = None) -> List[str]:
        """Пути треков для MPD (при необходимости - только выбранные)."""
        if names is None:
            return [str(path) for path in self.list_tracks()]
        return [str(self._safe_path(name)) for name in names]

    def is_empty(self) -> bool:
        """Пуст ли плейлист."""
        return not self.list_tracks()
