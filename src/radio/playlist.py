"""Локальный «Мой плейлист»: каталог музыки, добавление и удаление треков.

Каталог задаётся через ``config.paths.music_dir``. Имена файлов защищены от
выхода за пределы каталога (path traversal).
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Iterable, List, Optional

log = logging.getLogger(__name__)

#: Поддерживаемые расширения аудио.
AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".ogg", ".oga", ".opus", ".wav", ".flac", ".m4a", ".aac"}
)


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
        """Сохраняет загруженный из веб-формы файл в плейлист."""
        target = self._safe_path(filename)
        if target.suffix.lower() not in AUDIO_EXTENSIONS:
            raise PlaylistError(f"Неподдерживаемый формат: {target.suffix}")
        self.ensure_dir()
        target.write_bytes(data)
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
        """Пути треков для MPD (при необходимости — только выбранные)."""
        if names is None:
            return [str(path) for path in self.list_tracks()]
        return [str(self._safe_path(name)) for name in names]

    def is_empty(self) -> bool:
        """Пуст ли плейлист."""
        return not self.list_tracks()
