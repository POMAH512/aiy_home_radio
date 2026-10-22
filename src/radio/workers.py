"""Единый владелец фоновых потоков сервиса.

Раньше каждый компонент (индикатор LED, жесты кнопки, фоновые фразы, синк
волны) создавал поток сам и сам же пытался его остановить. В итоге порядок
остановки зависел от порядка вызовов, а «зависший» поток нигде не был виден.

:class:`Workers` — один реестр на сервис:

- :meth:`spawn` запускает поток и запоминает его;
- :meth:`register` добавляет «стоппер» компонента (``stop``/``close``);
- :meth:`stop_all` вызывает стопперы в ОБРАТНОМ порядке регистрации (что
  запущено позже — гасится раньше), затем ждёт потоки с общим дедлайном и
  возвращает имена тех, кто не остановился (для предупреждения в логе).

Повторный :meth:`stop_all` ничего не делает (идемпотентно). Ошибка одного
стоппера не мешает остановить остальные.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, List, Optional, Tuple

log = logging.getLogger(__name__)


class Workers:
    """Реестр фоновых потоков и их стопперов (один на сервис)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._threads: List[Tuple[str, threading.Thread]] = []
        self._stoppers: List[Tuple[str, Callable[[], None]]] = []
        self._stopped = False

    # --- запуск -----------------------------------------------------------

    def spawn(
        self,
        name: str,
        target: Callable[..., object],
        *,
        args: Tuple[object, ...] = (),
        kwargs: Optional[dict] = None,
        daemon: bool = True,
    ) -> threading.Thread:
        """Запускает поток ``name`` и берёт его на учёт."""
        thread = threading.Thread(
            target=target,
            args=args,
            kwargs=dict(kwargs or {}),
            name=name,
            daemon=daemon,
        )
        with self._lock:
            if getattr(self, "_stopped", False):
                # Реестр уже остановлен: не плодим потоки после stop_all.
                return thread
            self._threads.append((name, thread))
            # Стартуем под замком: stop_all не должен успеть сделать join()
            # ещё не запущенного потока (RuntimeError: cannot join thread
            # before it is started).
            thread.start()
        return thread

    def register(self, name: str, stop: Callable[[], None]) -> None:
        """Добавляет стоппер компонента (вызван в обратном порядке)."""
        with self._lock:
            self._stoppers.append((name, stop))

    # --- состояние --------------------------------------------------------

    def alive(self) -> List[str]:
        """Имена ещё живых потоков из реестра."""
        with self._lock:
            items = list(self._threads)
        return [name for name, thread in items if thread.is_alive()]

    def stop_all(self, timeout: float = 3.0) -> List[str]:
        """Останавливает всё: стопперы, затем join с общим дедлайном.

        Возвращает имена потоков, которые остались живы (обычно пусто).
        Повторный вызов безопасен.
        """
        with self._lock:
            if self._stopped:
                return []
            self._stopped = True
            stoppers = list(reversed(self._stoppers))
            threads = list(self._threads)
            self._stoppers.clear()

        for name, stop in stoppers:
            try:
                stop()
            except Exception as exc:  # noqa: BLE001 - гасим остальное в любом случае
                log.warning("Поток %s: остановка не удалась: %s", name, exc)

        current = threading.current_thread()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for name, thread in threads:
            if thread is current:
                continue
            remaining = deadline - time.monotonic()
            try:
                thread.join(timeout=max(0.0, remaining))
            except RuntimeError as exc:
                # Поток мог быть зарегистрирован, но не запущен (например,
                # stop_all пришёл раньше start).
                log.debug("Поток %s не запущен, join пропущен: %s", name, exc)

        still_alive = [
            name for name, thread in threads if thread is not current and thread.is_alive()
        ]
        if still_alive:
            log.warning("Не остановились потоки: %s", ", ".join(still_alive))
        return still_alive
