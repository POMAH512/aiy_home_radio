"""Локальная библиотека «Моего плейлиста»: история прослушиваний и LRU-вытеснение.

Библиотека — это каталог ``config.paths.music_dir`` (отдельного SSD нет). Чтобы
сервер youtubot не качал повторно уже имеющиеся треки, ``known.txt`` содержит ВСЕ
имена библиотеки (см. :func:`radio.order.known_titles`).

История прослушиваний хранится в ``data/play_history.json`` как
``{имя_файла: timestamp}``. При переполнении буфера вытесняются самые давно
использованные треки: ключ — время последнего прослушивания, а если трек ещё не
играли — время изменения файла (свежескачанный считается «свежим» и не уходит
раньше по-настоящему старых).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .playlist import AUDIO_EXTENSIONS

log = logging.getLogger(__name__)

#: Имя файла истории в каталоге данных.
HISTORY_FILENAME = "play_history.json"

#: Имя файла «известных» названий (переживает удаление файлов) в каталоге данных.
KNOWN_FILENAME = "known.json"


def history_path(data_dir: Path) -> Path:
    """Путь к файлу истории прослушиваний."""
    return Path(data_dir) / HISTORY_FILENAME


def known_path(data_dir: Path) -> Path:
    """Путь к файлу «известных» названий (для ``known.txt``)."""
    return Path(data_dir) / KNOWN_FILENAME


def load_known(path: Path) -> List[str]:
    """Читает персистентный список «известных» названий (отсортированный)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = list(data.keys())
    if not isinstance(data, list):
        return []
    return sorted({str(item).strip() for item in data if str(item).strip()})


def save_known(path: Path, names: List[str]) -> None:
    """Атомарно сохраняет список «известных» названий (tmp + ``os.replace``)."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(
            json.dumps(sorted({str(n).strip() for n in names if str(n).strip()}), ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        log.debug("known: не удалось сохранить список", exc_info=True)


def add_known(path: Path, name: str) -> List[str]:
    """Добавляет название в «известные» (если нет); возвращает отсортированный список.

    Список ПЕРСИСТЕНТНЫЙ: имя остаётся даже после удаления файла, поэтому сервер
    not рe-скачивает уже виденное (наше единственное улучшение над legacy).
    """
    name = str(name).strip()
    current = set(load_known(path))
    if not name or name in current:
        return sorted(current)
    current.add(name)
    result = sorted(current)
    save_known(path, result)
    return result


def load_play_history(path: Path) -> Dict[str, float]:
    """Читает историю ``{имя: ts}``; при отсутствии/ошибке — пустой словарь."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: Dict[str, float] = {}
    for name, ts in data.items():
        try:
            result[str(name)] = float(ts)
        except (TypeError, ValueError):
            continue
    return result


def save_play_history(path: Path, history: Dict[str, float]) -> None:
    """Атомарно сохраняет историю (tmp + ``os.replace``)."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("play_history: не удалось сохранить историю", exc_info=True)


def mark_played(path: Path, name: str, ts: Optional[float] = None) -> Dict[str, float]:
    """Отмечает трек проигранным «сейчас» (для LRU). Возвращает историю."""
    name = Path(str(name)).name
    if not name:
        return load_play_history(path)
    history = load_play_history(path)
    history[name] = float(ts) if ts is not None else time.time()
    save_play_history(path, history)
    return history


def _audio_files(directory: Path) -> List[Path]:
    """Аудиофайлы каталога (без обложек и прочего)."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    return [
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    ]


def evict_to_fit(
    directory: Path,
    buffer_size: int,
    history: Dict[str, float],
    keep: Optional[Iterable[str]] = None,
) -> List[str]:
    """Вытесняет самые давно использованные треки, пока файлов > ``buffer_size``.

    Ключ вытеснения: ``history.get(name)``, иначе время изменения файла (mtime).
    ``keep`` — имена, которые удалять НЕЛЬЗЯ (текущий трек и очередь MPD):
    они не считаются вытесняемыми, но входят в общий размер.
    Возвращает список имён удалённых файлов.
    """
    tracks = _audio_files(directory)
    limit = max(0, int(buffer_size))
    overflow = len(tracks) - limit
    if overflow <= 0:
        return []

    keep_names = {Path(str(name)).name for name in (keep or ())}

    def recency(path: Path) -> float:
        recorded = history.get(path.name)
        if recorded is not None:
            return recorded
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    tracks.sort(key=recency)
    removed: List[str] = []
    for path in tracks:
        if len(tracks) - len(removed) <= limit:
            break
        if path.name in keep_names:
            continue  # играет/стоит в очереди — не трогаем
        try:
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            log.warning("Не удалось вытеснить %s: %s", path.name, exc)
    if removed:
        log.info("Вытеснено из буфера: %d", len(removed))
    return removed
