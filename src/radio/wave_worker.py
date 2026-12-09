"""Фоновый топ-ап ЖИВОЙ очереди «Моего плейлиста».

Зачем: забор треков с сервера youtubot по SFTP - медленная сетевая операция.
Раньше он выполнялся в потоке Flask-запроса и на слабом Raspberry Pi «звёзд»
получившего запрос, из-за чего MPD (тот же процессор) захлёбывался и эфир
прерывался.

Работы разведены по независимым циклам-потокам (единый владелец -
:class:`radio.workers.Workers`), чтобы медленная работа не задерживала
чувствительные ко времени:

- ``wave-sync`` - сеть/autoplay: ``top_up_tick``, отложенные заказы и
  ``autoplay.tick`` раз в ``autoplay.poll_interval`` (30 с) и по ``kick``;
- ``wave-schedule`` - пометка смены трека и опрос расписания объявлений раз в
  ``autoplay.schedule_interval`` (10 с): SFTP и объявления его не ждут;
- ``wave-amp`` - страховка усилителя voiceHAT раз в ``autoplay.amp_interval``
  (30 с, не чаще прежнего; дополнительно разрежается ``AmpBackoff``);
- ``wave-maintenance`` - страховка ``consume``/обслуживание очереди раз в
  ``autoplay.consume_interval`` (30 с), независимо от SFTP.

Гарантии:

- **ровно один сетевой такт** (замок): повторные ``kick`` во время идущего
  такта не запускают второй забор;
- **не блокирует** вызывающий поток: ``kick`` возвращается немедленно;
- каждый поток понижает приоритет (``os.nice(19)``) и спит свой интервал;
- ошибка одной работы логируется и не завершает её цикл и не валит остальные;
- при остановке все циклы завершаются, потоки зарегистрированы в ``Workers``;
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
from .order import (
    flush_pending_orders,
    load_pending_orders,
    local_audio_names,
    resolve_title,
    top_up_tick,
)
from .scheduler import (
    DEFAULT_CATCH_UP_MINUTES,
    MAX_CATCH_UP_MINUTES,
    Scheduler,
    parse_schedule,
    resolve_sound,
)
from .weather import get_weather_text
from .workers import Workers
from .yt_fetcher import YtFetcher

log = logging.getLogger(__name__)

#: Приоритет фонового потока (POSIX nice; на не-POSIX тихо игнорируется).
NICE_LEVEL = 19

#: Значения по умолчанию, если конфигурация их не задала.
DEFAULT_LIST_TARGET = 3
DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_SCHEDULE_INTERVAL = 10.0
DEFAULT_AMP_INTERVAL = 30.0
DEFAULT_CONSUME_INTERVAL = 30.0

#: Период сетевого такта, когда ничего не ждём от сервера, сек.
#:
#: ``autoplay.poll_interval`` (на устройстве 10 с) - это ритм ОЖИДАНИЯ волны.
#: В остальное время сервер не нужен: очередь полна, заказов нет. Раньше такт
#: всё равно открывал SSH каждые 10 с - 300+ входов в час круглосуточно, что и
#: шумно, и заметно снаружи. Теперь спокойный ритм 60 с, а если очередь полна -
#: такт вообще не ходит в сеть (см. :meth:`WaveSyncWorker._needs_network`).
IDLE_POLL_INTERVAL = 60.0

#: Пороги (сек) ожидания волны и соответствующие периоды опроса.
#:
#: Первый опрос - сразу по ``poll_interval`` (на устройстве 10 с): волна может
#: прийти и быстро. Дальше период растёт: 10 → 15 → 20 → 30 → 45 → 60 с.
#: Считаем по ВРЕМЕНИ ожидания, а не по числу тактов: флаг ``pending`` в
#: ``wave_state.json`` гаснет, как только сервер съел ``request.txt``, и счётчик
#: тактов на этом сбрасывался (замер 26.10.2026: 7 подключений за 117 с).
PENDING_BACKOFF_AFTER = (15.0, 30.0, 50.0, 80.0, 120.0)
PENDING_BACKOFF_STEPS = (1.0, 1.5, 2.0, 3.0, 4.5, 6.0)

#: Сколько ждать остановки собственных потоков при вызове ``stop``.
DEFAULT_STOP_TIMEOUT = 5.0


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
        workers: Optional[Workers] = None,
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
        #: Владелец потоков: сервисный ``Workers`` либо собственный (для
        #: автономного использования/тестов). Новые потоки заводятся только
        #: через него, поэтому ``stop_all`` сервиса не оставит их живыми.
        self._workers = workers if workers is not None else Workers()
        self._owns_workers = workers is None

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._threads: List[threading.Thread] = []
        self._started = False
        self._running = False
        self._added: List[str] = []
        self._error: Optional[str] = None
        #: Первый сетевой такт всегда ходит на сервер: выложить ``known.txt`` и
        #: забрать оставшиеся там файлы после старта/перезагрузки.
        self._first_network_tick = True
        #: Момент, когда впервые увидели ``pending`` (monotonic): от него
        #: считается backoff опроса сервера, пока волна в пути.
        self._pending_since: Optional[float] = None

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

    def _interval(self, name: str, default: float) -> float:
        """Целочисленно-безопасный период из конфига (не меньше 1 с)."""
        value = getattr(self._autoplay, name, None)
        if value is None:
            return default
        try:
            return max(1.0, float(value))
        except (TypeError, ValueError):
            return default

    @property
    def poll_interval(self) -> float:
        return self._interval("poll_interval", DEFAULT_POLL_INTERVAL)

    def _wave_pending(self) -> bool:
        """``pending`` волны; ошибка чтения состояния считается «ждём»."""
        try:
            return bool(self._wave.is_pending())
        except Exception:  # noqa: BLE001 - заглушки/файл состояния
            return True

    @property
    def network_interval(self) -> float:
        """Период сетевого цикла: частый только в начале ожидания волны.

        Пока ``pending`` (мы заказали волну и ждём манифест), первый опрос идёт
        через ``poll_interval``, затем период растёт с временем ожидания
        (:data:`PENDING_BACKOFF_AFTER` → :data:`PENDING_BACKOFF_STEPS`) до
        :data:`IDLE_POLL_INTERVAL`.

        Время ждём от :attr:`_pending_since`, а не число тактов: флаг
        ``pending`` гаснет, как только воркер youtubot съел ``request.txt``,
        хотя волны ещё нет. Момент ожидания сбрасывается только при приходе
        нового манифеста (:meth:`_log_wave_arrival`).
        """
        if not self._wave_pending():
            return max(self.poll_interval, IDLE_POLL_INTERVAL)
        base = self.poll_interval
        waited = 0.0
        if self._pending_since is not None:
            waited = max(0.0, time.monotonic() - self._pending_since)
        index = sum(1 for edge in PENDING_BACKOFF_AFTER if waited >= edge)
        grown = base * PENDING_BACKOFF_STEPS[index]
        return min(grown, max(base, IDLE_POLL_INTERVAL))

    @property
    def schedule_interval(self) -> float:
        return self._interval("schedule_interval", DEFAULT_SCHEDULE_INTERVAL)

    @property
    def amp_interval(self) -> float:
        return self._interval("amp_interval", DEFAULT_AMP_INTERVAL)

    @property
    def consume_interval(self) -> float:
        return self._interval("consume_interval", DEFAULT_CONSUME_INTERVAL)

    # --- жизненный цикл ---------------------------------------------------

    def start(self) -> None:
        """Запускает циклы (идемпотентно; уважает ``enabled``).

        Все потоки заводятся через :class:`~radio.workers.Workers`, поэтому
        сервисный ``stop_all`` видит их и дожидается завершения.
        """
        with self._lock:
            if self._started or not self.enabled:
                return
            self._started = True

        try:
            self._workers.register("wave-sync", self._request_stop)
            network = self._workers.spawn("wave-sync", self._network_loop)
            threads = [
                network,
                self._workers.spawn("wave-schedule", self._schedule_loop),
                self._workers.spawn("wave-amp", self._amp_loop),
                self._workers.spawn("wave-maintenance", self._maintenance_loop),
            ]
        except Exception as exc:  # noqa: BLE001 - webapp не должен падать
            # Раньше ``_started`` оставался True, и синк был выключен навсегда.
            with self._lock:
                self._started = False
            log.error("Синхронизация волны не запущена: %s", exc)
            return
        with self._lock:
            self._thread = network
            self._threads = threads

    def _request_stop(self) -> None:
        """Будит все циклы; сам поток не ждёт (стоппер для ``Workers``)."""
        self._stop.set()
        self._wake.set()

    def stop(self) -> None:
        """Просит все циклы завершиться и (для своего ``Workers``) ждёт их."""
        self._request_stop()
        if self._owns_workers:
            self._workers.stop_all(timeout=DEFAULT_STOP_TIMEOUT)

    def kick(self) -> Dict[str, Any]:
        """Просит немедленный такт и сразу возвращает снимок (не блокирует)."""
        self.start()
        if self._stop.is_set():
            # После stop() новый такт не запускаем: иначе ``_running`` остался
            # бы True навсегда и ``wait_idle()`` без таймаута завис.
            return self.snapshot()
        with self._lock:
            if not self._started or self._running or self._stop.is_set():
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
        """Дожидается завершения всех циклов (после :meth:`stop`)."""
        with self._lock:
            threads = list(self._threads)
        current = threading.current_thread()
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in threads:
            if thread is current:
                continue
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            thread.join(remaining)

    # --- внутреннее -------------------------------------------------------

    def _snapshot_locked(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "added": list(self._added),
            "pending": self._wave.is_pending(),
            "error": self._error,
            "target": self.list_target,
        }

    def _loop(
        self,
        name: str,
        interval: Callable[[], float],
        work: Callable[[], None],
        *,
        wake: Optional[threading.Event] = None,
    ) -> None:
        """Общий драйвер цикла: спит ``interval`` и повторяет ``work``.

        Ошибка работы логируется и НЕ завершает цикл: следующий такт снова
        попробует. ``wake`` (для сетевого цикла) позволяет разбудить поток
        через :meth:`kick`.
        """
        if self._nice:
            _renice()
        while not self._stop.is_set():
            if wake is not None:
                wake.wait(timeout=interval())
                wake.clear()
            else:
                self._stop.wait(timeout=interval())
            if self._stop.is_set():
                break
            try:
                work()
            except Exception as exc:  # noqa: BLE001 - цикл должен жить дальше
                log.warning("Фоновая работа %s завершилась ошибкой: %s", name, exc)

    def _network_loop(self) -> None:
        """Цикл сети/autoplay: добор очереди, отложенные заказы, продление."""
        self._loop(
            "wave-sync",
            lambda: self.network_interval,
            self._network_once,
            wake=self._wake,
        )

    def _schedule_loop(self) -> None:
        """Цикл расписания и истории треков (не ждёт SFTP и объявления)."""
        self._loop(
            "wave-schedule", lambda: self.schedule_interval, self._schedule_once
        )

    def _amp_loop(self) -> None:
        """Цикл страховки усилителя voiceHAT (свой ритм, не чаще прежнего)."""
        self._loop("wave-amp", lambda: self.amp_interval, self._amp_once)

    def _maintenance_loop(self) -> None:
        """Цикл обслуживания очереди: страховка ``consume`` независимо от SFTP."""
        self._loop(
            "wave-maintenance", lambda: self.consume_interval, self._maintenance_once
        )

    def _needs_network(self) -> bool:
        """Нужен ли внешний сервер в этом такте.

        ``False`` - очередь полна, волна не грузится, отложенных заказов нет:
        такт не открывает SSH вообще (в простое ноль подключений). Сомнительные
        случаи (MPD недоступен, состояние не прочитать) трактуются как «нужен»:
        лучше лишний такт, чем молча недокачанная очередь.
        """
        if self._first_network_tick:
            return True
        try:
            if self._wave.is_pending():
                return True
        except Exception:  # noqa: BLE001 - состояние волны недоступно
            return True
        try:
            queued = len(self._queue.queue_files())
        except Exception:  # noqa: BLE001 - MPD/заглушка без очереди
            return True
        if queued < self.list_target:
            return True
        try:
            if load_pending_orders(self._cfg.paths.data_dir):
                return True
        except Exception:  # noqa: BLE001 - файл заказов не прочитать
            return True
        return False

    def _network_once(self) -> None:
        """Сетевой такт: собрать статус, выполнить добор, опубликовать результат."""
        if self._wave_pending():
            if self._pending_since is None:
                self._pending_since = time.monotonic()
        sig_before = self._wave_sig()

        with self._lock:
            self._running = True
            self._added = []
            self._error = None

        added: List[str] = []
        error: Optional[str] = None
        fetcher = None
        try:
            if not self._needs_network():
                # Сеть не нужна: autoplay всё равно работает по локальному
                # состоянию (resume/fallback), а добор, known.txt и файлы
                # подождут следующего такта - сервер за это время не менялся.
                log.debug("Сетевой такт пропущен: очередь полна, запросов нет")
                # Волна не в пути: ожидание (если было) закончилось.
                self._pending_since = None
                if self._autoplay_engine is not None:
                    self._autoplay_engine.tick(fetcher)
                return
            self._first_network_tick = False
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
                self._autoplay_engine.tick(fetcher)
            self._log_wave_arrival(sig_before)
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

    def _wave_sig(self) -> Optional[str]:
        """Подпись текущего манифеста (или ``None``, если прочитать не вышло)."""
        try:
            return self._wave.read()[0]
        except Exception:  # noqa: BLE001 - состояние может быть заглушкой
            return None

    def _log_wave_arrival(self, sig_before: Optional[str]) -> None:
        """INFO о новой волне: сколько пунктов и чем они разложатся.

        Без этой строки не видно ни размера манифеста, ни времени ожидания -
        а именно они нужны, когда заказы идут чаще обычного.
        """
        try:
            sig_after = self._wave_sig()
            if sig_after is None or sig_after == sig_before:
                return
            waited: Optional[float] = None
            if self._pending_since is not None:
                waited = max(0.0, time.monotonic() - self._pending_since)
            self._pending_since = None
            _sig, titles, _cursor, _stall = self._wave.read()
            titles = list(titles)
            wait_note = (" за %.0f с" % waited) if waited is not None else ""
            if not titles:
                log.warning(
                    "autoplay: волна пустая%s - манифест без пунктов", wait_note
                )
                return
            disk, server = self._split_titles(titles)
            log.info(
                "autoplay: волна%s: пунктов %d, с диска %d, с сервера %d",
                wait_note,
                len(titles),
                disk,
                server,
            )
        except Exception as exc:  # noqa: BLE001 - метрика не ломает такт
            log.debug("Не удалось описать новую волну: %s", exc)

    def _split_titles(self, titles: List[str]) -> Tuple[int, int]:
        """Сколько пунктов уже на диске и сколько придётся брать с сервера."""
        try:
            local_names = local_audio_names(self._cfg.paths.music_dir)
            server_audio = self._wave.available()
        except Exception:  # noqa: BLE001 - метрика не критична
            return (0, 0)
        disk = server = 0
        for title in titles:
            try:
                resolved = resolve_title(title, server_audio, local_names)
            except Exception:  # noqa: BLE001
                resolved = None
            if resolved is None:
                continue
            if resolved[0] == "disk":
                disk += 1
            else:
                server += 1
        return (disk, server)

    def _schedule_once(self) -> None:
        """Такт расписания: пометка смены трека, затем назревшие объявления.

        Сбой каждой части ловится отдельно: расписание не мешает истории, а
        ошибка одного такта не останавливает цикл.
        """
        try:
            self._poll_track_change()
        except Exception as exc:  # noqa: BLE001 - история не ломает расписание
            log.warning("Треки: такт истории не удался: %s", exc)
        try:
            self._dispatch_schedule()
        except Exception as exc:  # noqa: BLE001 - расписание не ломает цикл
            log.warning("Расписание: такт диспетчера не удался: %s", exc)

    def _amp_once(self) -> None:
        """Такт страховки усилителя (ошибки только логируются)."""
        self._ensure_amp()

    def _maintenance_once(self) -> None:
        """Такт обслуживания очереди: идемпотентная страховка ``consume``."""
        self._reassert_consume()

    # --- расписание объявлений -------------------------------------------

    def _poll_track_change(self) -> None:
        """Помечает смену текущего трека и дожимает отложенные удаления.

        GET-запросы состояния (``/api/now``, ``/api/status``) намеренно ничего не
        меняют, поэтому историю/удаление ведёт серверный такт. ``self._queue`` -
        живой :class:`~radio.control.RadioController`; у заглушек в тестах метода
        может не быть - тогда шаг пропускается. Сбой MPD не ломает такт.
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
        переразбирается при изменении mtime/size - правки руками применяются без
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
        когда озвучивать нечего), и ``False`` при исключении - тогда отметку
        «сработало» не ставим и следующий опрос в окне повторит попытку.
        """
        action = getattr(entry, "action", "")
        try:
            if getattr(entry, "is_weather", False):
                text = get_weather_text(self._cfg)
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
        """Страховка усилителя voiceHAT: если MPD играет, а пин низкий - включить.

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
        логируются и НЕ выставляют ошибку такта. ``self._queue`` - это живой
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
