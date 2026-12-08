"""Обёртка над MPD через ``python-mpd2``.

Клиент подключается к локальному MPD (localhost:6600) и отдаёт аудио в
PulseAudio. Модуль не подключается при импорте — соединение устанавливается
лениво при первом вызове.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .config import MPDConfig

log = logging.getLogger(__name__)

#: Префиксы потоковых (радио) записей очереди.
_STREAM_PREFIXES = ("http://", "https://")


def _pos_key(entry: Dict[str, Any]) -> int:
    """Позиция записи очереди для сортировки (``-1``, если неизвестна)."""
    pos = entry.get("pos")
    return pos if isinstance(pos, int) else -1


class MPDBusyError(RuntimeError):
    """MPD занят: замок не удалось получить за отведённое время.

    Поднимается из :meth:`MPDController.locked` с ``timeout`` — управляющий запрос
    (next/pause) не «висит» за долгой фоновой операцией, а сразу отвечает
    «занято».
    """


class MPDController:
    """Тонкая, устойчивая к обрывам обёртка над MPD.

    Соединение и операции защищены ``threading.RLock``: ``python-mpd2`` не
    потокобезопасен, а один объект-контроллер используется и GPI-потоком, и
    несколькими потоками Flask. ``RLock`` реентерабелен, поэтому вложенные
    вызовы (``_call`` внутри составной операции) не приводят к дедлоку.
    """

    def __init__(self, config: MPDConfig) -> None:
        self._config = config
        self._client = None  # type: ignore[assignment]
        self._lock = threading.RLock()

    @contextmanager
    def locked(self, timeout: Optional[float] = None) -> Iterator[None]:
        """Держит замок на время СОСТАВНОЙ операции (несколько команд MPD).

        Нужно, чтобы последовательности вроде ``clear`` → ``add`` → ``play`` не
        перемешивались с параллельными запросами из других потоков.

        ``timeout`` (сек) — ограниченное ожидание: если замок занят дольше,
        ожидание снимается и поднимается :class:`MPDBusyError` (веб-слой отвечает
        «занято»), чтобы управляющий запрос не «висел» за фоновым тактом. ``None``
        — ждать без ограничения (для внутренних коротких операций).
        """
        if timeout is None:
            self._lock.acquire()
            try:
                yield
            finally:
                self._lock.release()
            return
        if not self._lock.acquire(timeout=timeout):
            raise MPDBusyError(f"MPD занят дольше {timeout:g} с")
        try:
            yield
        finally:
            self._lock.release()

    # --- подключение -----------------------------------------------------

    def connect(self):
        """Устанавливает соединение с MPD (идемпотентно)."""
        with self._lock:
            if self._client is not None:
                return self._client
            # Импорт ленивый: модуль импортируется и без установленного python-mpd2.
            from mpd import MPDClient

            client = MPDClient()
            client.timeout = self._config.timeout
            client.idletimeout = None
            client.connect(self._config.host, self._config.port)
            if self._config.password:
                client.password(self._config.password)
            self._client = client
            return client

    def close(self) -> None:
        """Закрывает соединение (если открыто)."""
        with self._lock:
            if self._client is None:
                return
            try:
                self._client.close()
            except Exception:  # noqa: BLE001 - соединение уже могло отвалиться
                pass
            finally:
                self._client = None

    def is_connected(self) -> bool:
        """Проверяет, установлено ли соединение с MPD."""
        with self._lock:
            return self._client is not None

    def _call(self, method: str, *args: Any) -> Any:
        """Вызывает метод MPD, переподключаясь при обрыве/таймауте.

        ``CommandError`` (штатный ответ MPD, напр. «No such directory») пробрасываем
        как есть. Любую другую ошибку (обрыв, таймаут, рассинхрон протокола) считаем
        потерей соединения: закрываем сокет и переподключаемся, повторяя вызов.
        """
        from mpd import CommandError
        from mpd import ConnectionError as MPDConnectionError

        with self._lock:
            last: Optional[Exception] = None
            for attempt in range(3):
                client = self.connect()
                try:
                    return getattr(client, method)(*args)
                except CommandError:
                    raise
                except MPDConnectionError as exc:
                    last = exc
                    log.warning("MPD: соединение потеряно (%s), переподключаюсь", method)
                    self.close()
                except Exception as exc:  # noqa: BLE001 - таймаут/ProtocolError и пр.
                    last = exc
                    log.warning("MPD: ошибка %s (%s), переподключаюсь", method, exc)
                    self.close()
            if last is not None:
                raise last
            return None

    # --- воспроизведение -------------------------------------------------

    def play_stream(self, url: str) -> bool:
        """Играет поток, НЕ стирая локальную очередь (rpi ``queue_ops.play_station``).

        Порядок: остановить текущее воспроизведение, убрать прежние потоки
        (локальные треки остаются), дописать ``url`` в конец, найти его позицию
        и играть её. Возвращает ``False``, если поток не удалось поставить
        в очередь.

        ``stop()`` перед чисткой нужен, чтобы старый поток не «доигрывал»
        из буфера MPD (``audio_buffer_size`` 16 МиБ): иначе при переключении
        станции слышно хвост предыдущей. 12.11.2026.
        """
        with self._lock:
            try:
                self.stop()
            except Exception:  # noqa: BLE001 - стоп не критичен
                pass
            self.purge_streams()
            self.add(url)
            pos = None
            for item in self.queue():
                if item.get("file") == url:
                    pos = item.get("pos")
                    break
            if pos is None:
                return False
            self.play_pos(pos)
            return True

    def purge_streams(self) -> int:
        """Удаляет из очереди все потоковые (http/https) записи.

        Локальные файлы «Моего плейлиста» НЕ трогает. Возвращает число удалённых.
        """
        removed = 0
        with self._lock:
            for item in sorted(self.queue(), key=_pos_key, reverse=True):
                file = str(item.get("file") or "")
                pos = item.get("pos")
                if pos is None or not file.startswith(_STREAM_PREFIXES):
                    continue
                self.delete_pos(pos)
                removed += 1
        return removed

    def play_local(self, path: str) -> None:
        """Ставит в очередь локальный файл (или папку), СТИРАЯ очередь, и играет."""
        with self._lock:
            self._call("clear")
            self._call("add", path)
            self._call("play")

    def load_queue(self, paths: List[str], play: bool = True) -> None:
        """Загружает список локальных путей в очередь и (опц.) играет."""
        with self._lock:
            self._call("clear")
            for path in paths:
                self._call("add", path)
            if play:
                self._call("play")

    def add(self, path: str) -> None:
        """Дописывает путь в конец очереди, НЕ стирая её."""
        self._call("add", path)

    def move(self, from_pos: int, to_pos: int) -> None:
        """Переставляет запись очереди с позиции ``from_pos`` на ``to_pos``."""
        self._call("move", int(from_pos), int(to_pos))

    def play_pos(self, pos: int) -> None:
        """Начинает воспроизведение с указанной позиции очереди."""
        self._call("play", int(pos))

    def consume(self, enabled: bool) -> None:
        """Включает/выключает ``consume``: проигранное уходит из очереди само."""
        self._call("consume", 1 if enabled else 0)

    def update(self, path: str = "") -> None:
        """Просит MPD обновить базу (при необходимости дождитесь ``wait_update``)."""
        self._call("update", path)

    def wait_update(self, timeout: float = 10.0) -> None:
        """Ограниченно ждёт завершения обновления базы MPD."""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if "updating_db" not in self.status():
                return
            time.sleep(0.2)

    def play(self) -> None:
        """Продолжает воспроизведение на паузе."""
        self._call("play")

    def pause(self) -> None:
        """Ставит воспроизведение на паузу."""
        self._call("pause", 1)

    def stop(self) -> None:
        """Останавливает воспроизведение."""
        self._call("stop")

    def next(self) -> None:
        """Следующий трек очереди."""
        self._call("next")

    def toggle(self) -> None:
        """Переключает play/pause, не сбиваясь при пограничных состояниях."""
        with self._lock:
            status = self.status()
            state = status.get("state")
            if state == "play":
                self.pause()
            else:
                self.play()

    # --- громкость -------------------------------------------------------

    def set_volume(self, volume: int) -> int:
        """Устанавливает громкость (0..100), возвращает фактическую."""
        clamped = max(0, min(100, int(volume)))
        self._call("setvol", clamped)
        return clamped

    def volume_step(self, delta: int, minimum: int = 0, maximum: int = 100) -> int:
        """Меняет громкость на ``delta`` с ограничением, возвращает новую."""
        with self._lock:
            current = self.volume()
            return self.set_volume(max(minimum, min(maximum, current + delta)))

    def volume(self) -> int:
        """Текущая громкость (0..100)."""
        status = self.status()
        try:
            return int(status.get("volume", 0))
        except (TypeError, ValueError):
            return 0

    # --- состояние -------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        """Словарь статуса MPD (state, volume, title и т.п.)."""
        return dict(self._call("status") or {})

    def current(self) -> Optional[Dict[str, Any]]:
        """Информация о текущем треке/потоке или ``None``."""
        song = self._call("currentsong") or {}
        return dict(song) if song else None

    def queue(self) -> List[Dict[str, Any]]:
        """Очередь MPD (``playlistinfo``) с нормализованными ключами.

        :returns: ``[{file, pos, title, artist, id, time}]`` в порядке проигрывания.
        """
        entries = self._call("playlistinfo") or []
        out: List[Dict[str, Any]] = []
        for entry in entries:
            item = dict(entry)
            raw_pos = item.get("Pos", item.get("pos"))
            try:
                pos = int(raw_pos) if raw_pos is not None else None
            except (TypeError, ValueError):
                pos = None
            out.append(
                {
                    "file": str(item.get("file", "") or ""),
                    "pos": pos,
                    "title": str(item.get("Title", item.get("title", "")) or ""),
                    "artist": str(item.get("Artist", item.get("artist", "")) or ""),
                    "id": str(item.get("Id", item.get("id", "")) or ""),
                    "time": item.get("Time", item.get("time")),
                }
            )
        return out

    def delete_pos(self, pos: int) -> None:
        """Удаляет запись очереди по позиции."""
        self._call("delete", int(pos))

    def delete_file(self, name: str) -> bool:
        """Удаляет из очереди все записи с этим файлом (по имени).

        :returns: ``True``, если хотя бы одна запись была убрана.
        """
        base = Path(str(name)).name
        if not base:
            return False
        with self._lock:
            positions = [
                item["pos"]
                for item in self.queue()
                if item.get("pos") is not None and Path(item["file"]).name == base
            ]
            removed = False
            for pos in sorted(positions, reverse=True):
                self.delete_pos(pos)
                removed = True
            return removed

    def outputs(self) -> List[Dict[str, Any]]:
        """Список аудио-выходов MPD."""
        return [dict(item) for item in (self._call("outputs") or [])]
