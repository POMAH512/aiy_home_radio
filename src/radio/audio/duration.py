"""Кэш длительности аудиофайлов: ``ffprobe`` только когда файл изменился.

Длительность нужна и для fade-out, и для оценки таймаута/дренажа. Раньше
``ffprobe`` вызывался на каждый файл дважды (0.3–0.5 с на холодную), а у
коротких сэмплов это заметная доля задержки. Ключ — путь + mtime + размер,
так что изменённый файл пересчитывается сам; значения с ``None`` тоже
кэшируются (недоступный файл не дёргаем повторно).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Optional, Tuple

#: Сколько файлов помнить (мало памяти, но с запасом для джинглов и фраз).
DEFAULT_CAPACITY = 256

_Key = Tuple[str, int, int]


class DurationCache:
    """LRU-кэш ``(путь, mtime, размер) → длительность``."""

    def __init__(
        self,
        probe: Callable[[Path], Optional[float]],
        capacity: int = DEFAULT_CAPACITY,
    ) -> None:
        self._probe = probe
        self._capacity = max(1, int(capacity))
        self._lock = threading.Lock()
        self._data: "OrderedDict[_Key, Optional[float]]" = OrderedDict()

    def duration(self, path) -> Optional[float]:
        """Длительность файла в секундах (``None``, если не определить)."""
        target = Path(path)
        key = self._key(target)
        if key is not None:
            with self._lock:
                if key in self._data:
                    self._data.move_to_end(key)
                    return self._data[key]
        value = self._probe(target)
        if key is not None:
            with self._lock:
                self._data[key] = value
                self._data.move_to_end(key)
                while len(self._data) > self._capacity:
                    self._data.popitem(last=False)
        return value

    def clear(self) -> None:
        """Забыть всё (например, после массового обновления файлов)."""
        with self._lock:
            self._data.clear()

    @staticmethod
    def _key(path: Path) -> Optional[_Key]:
        """Ключ кэша или ``None``, если файл не читается (тогда не кэшируем)."""
        try:
            stat = path.stat()
        except OSError:
            return None
        try:
            name = str(path.resolve())
        except OSError:
            name = str(path)
        return (name, int(stat.st_mtime_ns), int(stat.st_size))
