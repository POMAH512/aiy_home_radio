"""Фоновый топ-ап ЖИВОЙ очереди «Моего плейлиста».

Зачем: забор треков с сервера youtubot по SFTP — медленная сетевая операция.
Раньше он выполнялся в потоке Flask-запроса и на слабом Raspberry Pi «звёзд»
получившего запрос, из-за чего MPD (тот же процессор) захлёбывался и эфир
прерывался.

Теперь это ОДИН долгоживущий демон-поток, который раз в ``autoplay.poll_interval``
(и по требованию ``kick``) держит живую очередь MPD в размере
``autoplay.list_target`` строго в порядке манифеста волны (порт rpi
``WaveFetcher._replenish`` + ``_drain_when_full`` + cap библиотеки).

Гарантии:

- **ровно один воркер** (замок): повторные ``kick`` во время идущего такта не
  запускают второй забор;
- **не блокирует** вызывающий поток: ``kick`` возвращается немедленно;
- поток понижает приоритет (``os.nice(19)``) и спит ``poll_interval`` между
  автоматическими тактами;
- никаких бесконечных циклов: такт ограничен флагом pending и курсором волны, а
  SFTP-вызовы ограничены таймаутами/повторами.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import amp
from .control import SOURCE_PLAYLIST
from .holidays import get_holiday_text
from .order import flush_pending_orders, top_up_tick
from .scheduler import (
    DEFAULT_CATCH_UP_MINUTES,
    MAX_CATCH_UP_MINUTES,
    Scheduler,
    parse_schedule,
    resolve_sound,
)
from .weather import get_weather_text
from .yt_fetcher import YtFetcher

log = logging.getLogger(__name__)

#: Приоритет фонового потока (POSIX nice; на не-POSIX тихо игнорируется).
NICE_LEVEL = 19

#: Значения по умолчанию, если конфигурация их не задала.
DEFAULT_LIST_TARGET = 3
DEFAULT_POLL_INTERVAL = 30.0


def _renice(level: int = NICE_LEVEL) -> None:
    """Понижает приоритет текущего потока (``os.nice``); ошибки не критичны."""
    try:
        import os

        nice = getattr(os, "nice", None)
        if nice is not None:
            nice(level)
    except Exception:  # noqa: BLE001 - не-POSIX/нет прав: просто не понижаем
        log.debug("Не удалось понизить приоритет воркера волны", exc_info=True)


def _mpd_playing(mpd: Any) -> bool:
    """Дешёвая проверка: MPD в состоянии ``play`` (для страховки усилителя)."""
    if mpd is None:
        return False
    try:
        if hasattr(mpd, "status"):
            return (mpd.status() or {}).get("state") == "play"
        state = getattr(mpd, "state", None)
        if callable(state):
            return state() == "play"
    except Exception:  # noqa: BLE001 - MPD может быть недоступен
        return False
    return False


class WaveSyncWorker:
    """Долгоживущий поток, поддерживающий живую очередь в размере ``list_target``."""

    def __init__(
        self,
        cfg: Any,
        wave: Any,
        queue: Any,
        *,
        fetcher_factory: Optional[Callable[[], Any]] = None,
        tick_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        autoplay: Any = None,
        scheduler: Any = None,
        schedule_path: Optional[Any] = None,
        sleep: Callable[[float], None] = time.sleep,
        nice: bool = True,
    ) -> None:
        self._cfg = cfg
        self._wave = wave
        self._queue = queue
        self._fetcher_factory = fetcher_factory or (
            lambda: YtFetcher(cfg.youtubot, cfg.net)
        )
        self._tick = tick_fn or top_up_tick
        self._autoplay_engine = autoplay
        #: Готовый планировщик (инъекция для тестов): переразбор файла не делается.
        self._provided_scheduler = scheduler
        #: Явный путь к ``schedule.txt`` (иначе берётся ``cfg.paths.schedule_file``).
        self._schedule_path = Path(schedule_path) if schedule_path is not None else None
        #: Лениво собранный планировщик и подпись файла (mtime_ns, size).
        self._scheduler: Any = None
        self._schedule_signature: Optional[Tuple[int, int]] = None
        self._sleep = sleep
        self._nice = nice

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self._running = False
        self._added: List[str] = []
        self._error: Optional[str] = None

    # --- свойства конфигурации -------------------------------------------

    @property
    def _autoplay(self) -> Any:
        return getattr(self._cfg, "autoplay", None)

    @property
    def enabled(self) -> bool:
        return bool(getattr(self._autoplay, "enabled", True))

    @property
    def list_target(self) -> int:
        try:
            return max(0, int(getattr(self._autoplay, "list_target", DEFAULT_LIST_TARGET)))
        except (TypeError, ValueError):
            return DEFAULT_LIST_TARGET

    @property
    def poll_interval(self) -> float:
        try:
            return max(1.0, float(getattr(self._autoplay, "poll_interval", DEFAULT_POLL_INTERVAL)))
        except (TypeError, ValueError):
            return DEFAULT_POLL_INTERVAL

    # --- жизненный цикл ---------------------------------------------------

    def start(self) -> None:
        """Запускает долгоживущий поток (идемпотентно; уважает ``enabled``)."""
        with self._lock:
            if self._started or not self.enabled:
                return
            self._started = True
            self._thread = threading.Thread(
                target=self._loop, name="wave-sync", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Просит поток завершиться после текущего такта."""
        self._stop.set()
        self._wake.set()

    def kick(self) -> Dict[str, Any]:
        """Просит немедленный такт и сразу возвращает снимок (не блокирует)."""
        self.start()
        with self._lock:
            if not self._started or self._running:
                return self._snapshot_locked()
            self._running = True
            self._added = []
            self._error = None
        self._wake.set()
        return self.snapshot()

    def snapshot(self) -> Dict[str, Any]:
        """Текущий статус воркера (без запуска)."""
        with self._lock:
            return self._snapshot_locked()

    def wait_idle(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Ждёт окончания текущего такта (для тестов/выключения)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._running:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._cond.wait(remaining)
        return self.snapshot()

    def join(self, timeout: Optional[float] = None) -> None:
        """Дожидается завершения потока (после :meth:`stop`)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # --- внутреннее -------------------------------------------------------

    def _snapshot_locked(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "added": list(self._added),
            "pending": self._wave.is_pending(),
            "error": self._error,
            "target": self.list_target,
        }

    def _loop(self) -> None:
        if self._nice:
            _renice()
        while not self._stop.is_set():
            self._wake.wait(timeout=self.poll_interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            self._tick_once()

    def _tick_once(self) -> None:
        """Один такт: собрать статус, выполнить добор, опубликовать результат."""
        with self._lock:
            self._running = True
            self._added = []
            self._error = None

        added: List[str] = []
        error: Optional[str] = None
        fetcher = None
        try:
            # Обслуживание истории треков — ДО сетевых работ такта: GET-запросы
            # состояние не меняют, поэтому пометка «проигран» и отложенные
            # удаления дожимаются здесь. Сбой не должен мешать остальному такту.
            self._poll_track_change()
            # Объявления — ДО сетевых работ такта: SFTP-добор и autoplay могут
            # занять десятки секунд и «съесть» окно догона расписания. Сбой
            # расписания не должен мешать остальному такту.
            try:
                self._dispatch_schedule()
            except Exception as exc:  # noqa: BLE001 - расписание не ломает такт
                log.warning("Расписание: такт диспетчера не удался: %s", exc)
            fetcher = self._fetcher_factory()
            result = self._tick(
                self._cfg, self._wave, fetcher, self._queue, self.list_target
            )
            raw = result.get("added")
            added = list(raw) if isinstance(raw, (list, tuple)) else []
            # Отложенный заказ пользователя уходит РАНЬШЕ автозаказа: после записи
            # request.txt autoplay сам увидит pending и не будет мешать. Сбой
            # отправки не должен ронять такт.
            try:
                flush_pending_orders(self._cfg, self._queue, self._wave, fetcher)
            except Exception as exc:  # noqa: BLE001 - такт не падает
                log.warning("Отложенный заказ: отправка не удалась: %s", exc)
            if self._autoplay_engine is not None:
                self._autoplay_engine.tick()
            self._ensure_amp()
            # Страховка ``consume``: в режиме плейлиста проигранное обязано уходить
            # из живой очереди, иначе топ-ап видит «полно» и волна замирает.
            self._reassert_consume()
        except Exception as exc:  # noqa: BLE001 - воркер не должен падать наружу
            error = str(exc)
            log.warning("Фоновый такт волны завершился ошибкой: %s", exc)
        finally:
            if fetcher is not None:
                try:
                    fetcher.close()
                except Exception:  # noqa: BLE001
                    log.debug("Не удалось закрыть фетчер волны", exc_info=True)
            with self._cond:
                self._added = added
                self._error = error
                self._running = False
                self._cond.notify_all()

    # --- расписание объявлений -------------------------------------------

    def _poll_track_change(self) -> None:
        """Помечает смену текущего трека и дожимает отложенные удаления.

        GET-запросы состояния (``/api/now``, ``/api/status``) намеренно ничего не
        меняют, поэтому историю/удаление ведёт серверный такт. ``self._queue`` —
        живой :class:`~radio.control.RadioController`; у заглушек в тестах метода
        может не быть — тогда шаг пропускается. Сбой MPD не ломает такт.
        """
        poll = getattr(self._queue, "poll_track_change", None)
        if not callable(poll):
            return
        try:
            poll()
        except Exception:  # noqa: BLE001 - история не должна ломать такт
            log.debug(
                "Треки: не удалось обслужить историю/удаления", exc_info=True
            )

    def _resolve_schedule_path(self) -> Optional[Path]:
        """Путь к ``schedule.txt``: явный из конструктора, иначе из конфига."""
        if self._schedule_path is not None:
            return self._schedule_path
        paths = getattr(self._cfg, "paths", None)
        candidate = getattr(paths, "schedule_file", None) if paths is not None else None
        return Path(candidate) if candidate else None

    @staticmethod
    def _stat_signature(path: Path) -> Optional[Tuple[int, int]]:
        """Подпись файла ``(mtime_ns, size)`` или ``None``, если файла нет."""
        try:
            stat = path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _get_scheduler(self) -> Any:
        """Лениво собирает/пересобирает :class:`Scheduler` по ``schedule.txt``.

        Инъектированный планировщик возвращается как есть. Иначе файл
        переразбирается при изменении mtime/size — правки руками применяются без
        перезапуска. Отсутствующий файл даёт пустой планировщик (no-op).
        """
        if self._provided_scheduler is not None:
            return self._provided_scheduler

        path = self._resolve_schedule_path()
        if path is None:
            return None

        signature = self._stat_signature(path)
        if self._scheduler is None or signature != self._schedule_signature:
            self._scheduler = Scheduler(
                parse_schedule(path),
                catch_up_minutes=self.catch_up_minutes,
                started_at=datetime.now(),
            )
            self._schedule_signature = signature
        return self._scheduler

    @property
    def catch_up_minutes(self) -> int:
        """Окно догона расписания из конфига (по умолчанию 15 мин)."""
        value = getattr(self._autoplay, "catch_up_minutes", None)
        if value is None:
            return DEFAULT_CATCH_UP_MINUTES
        try:
            return max(0, min(MAX_CATCH_UP_MINUTES, int(value)))
        except (TypeError, ValueError):
            return DEFAULT_CATCH_UP_MINUTES

    def _dispatch_schedule(self) -> None:
        """Отправляет назревшие объявления расписания (best-effort).

        Любые сбои (разбор файла, получение текста, воспроизведение) логируются и
        НЕ прерывают такт воркера; одно сбойное событие не мешает остальным.

        Отметка «сработало» ставится планировщику только после успешной
        обработки события: сбой проигрывания оставляет его в окне догона, и
        следующий опрос повторит попытку.
        """
        try:
            scheduler = self._get_scheduler()
        except Exception as exc:  # noqa: BLE001 - расписание не критично
            log.debug("Расписание: не удалось подготовить планировщик: %s", exc)
            return
        if scheduler is None:
            return

        try:
            due = scheduler.poll() or []
        except Exception as exc:  # noqa: BLE001 - планировщик не должен ломать такт
            log.warning("Расписание: опрос не удался: %s", exc)
            return

        for entry in due:
            if self._dispatch_entry(entry):
                self._mark_fired(scheduler, entry)

    def _dispatch_entry(self, entry: Any) -> bool:
        """Обрабатывает одно событие расписания (погода/праздник/образец).

        Возвращает ``True``, если событие обработано успешно (включая случай,
        когда озвучивать нечего), и ``False`` при исключении — тогда отметку
        «сработало» не ставим и следующий опрос в окне повторит попытку.
        """
        action = getattr(entry, "action", "")
        try:
            if getattr(entry, "is_weather", False):
                text = get_weather_text(self._cfg.weather)
                if text:
                    self._queue.speak(text)
                return True
            if getattr(entry, "is_holiday", False):
                paths = self._cfg.paths
                text = get_holiday_text(paths.holiday_file, paths.birthday_file)
                if text:
                    self._queue.speak(text)
                return True

            sound = resolve_sound(action, self._cfg.paths.sounds_dir)
            if sound is not None:
                self._queue.play_sample(sound)
            return True
        except Exception as exc:  # noqa: BLE001 - одно событие не рвёт остальные
            log.warning("Расписание: событие %r не обработано: %s", action, exc)
            return False

    @staticmethod
    def _mark_fired(scheduler: Any, entry: Any) -> None:
        """Отмечает событие сработавшим, если планировщик это поддерживает."""
        mark = getattr(scheduler, "mark_fired", None)
        if not callable(mark):
            return
        try:
            mark(entry)
        except Exception as exc:  # noqa: BLE001 - отметка не критична для такта
            log.warning(
                "Расписание: не удалось отметить событие %r: %s",
                getattr(entry, "action", ""),
                exc,
            )

    def _ensure_amp(self) -> None:
        """Страховка усилителя voiceHAT: если MPD играет, а пин низкий — включить.

        Драйвер глушит усилитель на PCM STOP, поэтому после любой остановки звук
        может пропасть. Дёшево и не фатально: любые сбои только логируются.
        """
        try:
            mpd = getattr(self._queue, "mpd", None)
            if mpd is None or not _mpd_playing(mpd):
                return
            pin = getattr(getattr(self._cfg, "gpio", None), "amp_pin", None)
            if pin is None:
                pin = amp.DEFAULT_AMP_PIN
            if amp.read_amp_level(pin) == 0:
                amp.ensure_amp(pin=pin, mpd=mpd)
        except Exception:  # noqa: BLE001 - страховка не должна ломать такт
            log.debug("amp: фоновая проверка усилителя не удалась", exc_info=True)

    def _reassert_consume(self) -> None:
        """Страховка: в режиме «Мой плейлист» MPD ``consume`` должен быть включён.

        Идемпотентно (``consume(True)``) и best-effort: любые сбои только
        логируются и НЕ выставляют ошибку такта. ``self._queue`` — это живой
        :class:`~radio.control.RadioController`, поэтому используем его же
        :meth:`~radio.control.RadioController._apply_consume`.
        """
        try:
            if getattr(self._queue, "source", None) != SOURCE_PLAYLIST:
                return
            apply_consume = getattr(self._queue, "_apply_consume", None)
            if callable(apply_consume):
                apply_consume()
        except Exception:  # noqa: BLE001 - страховка не должна ломать такт
            log.debug("consume: фоновая страховка не удалась", exc_info=True)
