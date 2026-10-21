"""История прослушиваний и транзитные удаления файлов.

:class:`TrackLog` следит за сменой текущего трека: пишет историю
(``play_history.json``) и удаляет локальный файл, покинувший очередь, — но
только если в очереди осталась замена (последний локальный трек держим, чтобы
буфер не опустел). Файлы удаляются лишь при ``youtubot.remove_played_files``.

Сервис не ссылается на :class:`radio.control.RadioController`: конфиг, MPD и
читатели очереди передаются явно. ``RadioController.poll_track_change``
вызывается на серверном такте (см. :class:`radio.wave_worker.WaveSyncWorker`) и
передаёт сюда текущий трек — GET-запросы историю не пишут.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import library
from .config import Config

log = logging.getLogger(__name__)

#: Префиксы потоковых (радио) записей MPD — их не удаляем и не пишем в историю.
STREAM_PREFIXES = ("http://", "https://")


class TrackLog:
    """Пометка проигранного трека и удаление транзитных файлов.

    :param config: конфигурация (флаг ``youtubot.remove_played_files``).
    :param mpd: транспорт MPD — читается ``current()``/``queue()``, если не
        переданы явные читатели.
    :param queue_files: имена локальных треков живой очереди (по умолчанию — из
        ``mpd.queue()``).
    :param current_file_name: имя текущего/загруженного локального трека (по
        умолчанию — из ``mpd.current()``).
    :param music_dir: каталог локальной библиотеки (по умолчанию из конфига).
    :param history_path: файл истории (по умолчанию ``data/play_history.json``).
    :param logger: логгер сервиса (по умолчанию модульный).
    """

    def __init__(
        self,
        config: Config,
        mpd: Any,
        *,
        queue_files: Optional[Callable[[], List[str]]] = None,
        current_file_name: Optional[Callable[[], str]] = None,
        music_dir: Any = None,
        history_path: Any = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.config = config
        self.mpd = mpd
        self.music_dir = (
            Path(music_dir)
            if music_dir is not None
            else Path(config.paths.music_dir)
        )
        self.history_path = (
            Path(history_path)
            if history_path is not None
            else library.history_path(config.paths.data_dir)
        )
        self._log = logger or log
        self._queue_files_reader = queue_files or self._mpd_queue_files
        self._current_reader = current_file_name or self._mpd_current_file_name
        #: Последний помеченный (записанный в историю) локальный трек.
        self.last_marked: Optional[str] = None
        #: Файлы, покинувшие очередь, но пока не удалённые (нет замены — буфер).
        self.pending_delete: List[str] = []

    # --- история и удаление ----------------------------------------------

    def note_current(self, current: Dict[str, Any]) -> None:
        """Отслеживает смену трека: удаляет покинутый локальный файл (транзитный буфер).

        Трек, ушедший из очереди (проигран/пропущен), можно удалить — НО только
        если в очереди осталась замена (другой локальный трек). Последний локальный
        трек держим, чтобы буфер не остался пустым (см. ``pending_delete``).

        Stream-safe: если текущий файл — поток (``http://``/``https://``) или пуст,
        НЕ помечаем его проигранным и НЕ трогаем ``last_marked`` (это не локальный
        трек), но всё равно пробуем завершить отложенные удаления.
        """
        try:
            raw = str((current or {}).get("file") or "")
            if not raw or raw.startswith(STREAM_PREFIXES):
                # Поток/пусто: историю не пишем, ``last_marked`` не сбиваем.
                self.flush_pending_deletes()
                return
            file_name = Path(raw).name
            if file_name and file_name != self.last_marked:
                previous = self.last_marked
                self.last_marked = file_name
                try:
                    library.mark_played(self.history_path, file_name)
                except Exception:  # noqa: BLE001 - история не критична
                    self._log.debug(
                        "Не удалось записать историю: %s", file_name
                    )
                if previous:
                    self.delete_left_file(previous)
            self.flush_pending_deletes()
        except Exception as exc:  # noqa: BLE001 - отслеживание не критично
            self._log.debug("Не удалось отследить трек: %s", exc)

    def delete_left_file(self, name: str) -> None:
        """Удаляет локальный файл, покинувший очередь, — если есть замена.

        Файл НЕ трогаем, если это текущий/загруженный трек, если он ещё в очереди
        или если это ПОСЛЕДНИЙ локальный трек (буфер нельзя оставить пустым): такой
        файл откладываем до появления замены (``pending_delete``).
        """
        if not self._remove_enabled():
            return  # файлы остаются в библиотеке (размер держит LRU-вытеснение)
        base = Path(str(name)).name
        if not base or base.startswith(STREAM_PREFIXES):
            return
        if base == self._current_reader():
            return  # текущий/загруженный (в т.ч. на паузе/стопе) не удаляем
        try:
            queued = self._queue_files_reader()
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            self._log.debug("Не удалось прочитать очередь для удаления: %s", exc)
            return
        if base in queued:
            return  # ещё в очереди — не трогаем
        if not queued:
            # Замены нет: держим последний локальный файл, пока не появится новый.
            if base not in self.pending_delete:
                self.pending_delete.append(base)
            return
        self.unlink_local(base)

    def flush_pending_deletes(self) -> None:
        """Удаляет отложенные файлы, как только в очереди появилась замена.

        Отложенные (``pending_delete``) держались, чтобы буфер не опустел. Как
        только в очереди снова есть локальный трек — их можно удалить. Если трек
        вернулся в очередь или снова стал текущим — перестаём за ним следить.
        """
        if not self._remove_enabled():
            self.pending_delete = []
            return
        if not self.pending_delete:
            return
        try:
            queued = set(self._queue_files_reader())
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            self._log.debug(
                "Не удалось прочитать очередь для отложенного удаления: %s", exc
            )
            return
        current = self._current_reader()
        remaining: List[str] = []
        for base in self.pending_delete:
            if base in queued or base == current:
                continue  # вернулся/играет — не удаляем
            if not queued:
                remaining.append(base)  # замены всё ещё нет — держим
                continue
            self.unlink_local(base)
        self.pending_delete = remaining

    def unlink_local(self, name: str) -> None:
        """Удаляет файл локального трека из каталога (транзитный буфер)."""
        base = Path(str(name)).name
        if not base or base.startswith(STREAM_PREFIXES):
            return
        if not self._remove_enabled():
            self._log.debug("Проигранное оставлено на диске: %s", base)
            return
        target = Path(self.music_dir) / base
        try:
            if target.is_file():
                target.unlink()
                self._log.info("Удалён проигранный трек: %s", base)
        except OSError as exc:
            self._log.debug("Не удалось удалить %s: %s", base, exc)

    # --- читатели по умолчанию -------------------------------------------

    def _remove_enabled(self) -> bool:
        """Включено ли удаление проигранных файлов в конфиге."""
        return bool(getattr(self.config.youtubot, "remove_played_files", False))

    def _mpd_queue_files(self) -> List[str]:
        """Имена непотоковых треков очереди MPD (читатель по умолчанию)."""
        return [
            Path(str(entry.get("file") or "")).name
            for entry in self.mpd.queue()
            if entry.get("file")
            and not str(entry.get("file")).startswith(STREAM_PREFIXES)
        ]

    def _mpd_current_file_name(self) -> str:
        """Имя текущего локального трека MPD (читатель по умолчанию)."""
        try:
            current = self.mpd.current() or {}
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            self._log.debug("Не удалось прочитать текущий трек: %s", exc)
            return ""
        raw = str(current.get("file") or "")
        if not raw or raw.startswith(STREAM_PREFIXES):
            return ""
        return Path(raw).name
