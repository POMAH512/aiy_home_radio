"""Общий рефкаунт ducking для sink-input (музыки) на время объявлений.

Вложенные приглушения (бип во время объявления, два объявления подряд) не
должны снимать приглушение преждевременно. Поэтому исходная громкость читается
ОДИН раз на переходе ``0 → 1`` и восстанавливается ОДИН раз на ``1 → 0``;
промежуточные входы/выходы только меняют счётчик.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from .mixer import PulseMixer

log = logging.getLogger(__name__)


class SharedDuck:
    """Счётчик вложенных приглушений с одним владельцем исходной громкости."""

    def __init__(
        self,
        mixer: PulseMixer,
        level: int,
        restore: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._mixer = mixer
        self._level = int(level)
        self._restore = restore
        self._lock = threading.RLock()
        self._depth = 0
        self._sink: Optional[int] = None
        self._original: Optional[int] = None

    @property
    def active(self) -> bool:
        """Есть ли сейчас активное приглушение (глубина > 0)."""
        return self._depth > 0

    @property
    def depth(self) -> int:
        """Текущая глубина вложенности."""
        return self._depth

    def __enter__(self) -> "SharedDuck":
        with self._lock:
            self._depth += 1
            if self._depth == 1:
                self._duck()
        return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            if self._depth <= 0:
                return
            self._depth -= 1
            if self._depth == 0:
                self._unduck()

    def _duck(self) -> None:
        """Первый вход: запоминает исходную громкость и глушит."""
        try:
            sink = self._mixer.find_sink_input()
        except Exception as exc:  # noqa: BLE001 - доступ к PA не критичен
            log.debug("Ducking: не удалось найти sink-input: %s", exc)
            sink = None
        if sink is None:
            return
        try:
            original = self._mixer.get_volume(sink)
        except Exception as exc:  # noqa: BLE001 - без громкости нечего восстанавливать
            log.debug("Ducking: не удалось прочитать громкость #%s: %s", sink, exc)
            original = None
        self._sink = sink
        self._original = original
        if original is not None:
            self._mixer.set_volume(sink, self._level)

    def _unduck(self) -> None:
        """Последний выход: восстанавливает ровно один раз и обнуляет состояние."""
        sink, original = self._sink, self._original
        self._sink = None
        self._original = None
        if sink is None or original is None:
            return
        if self._restore is not None:
            try:
                self._restore(original)
            except Exception as exc:  # noqa: BLE001 - колбэк не должен ронять поток
                log.warning("Ducking: не удалось восстановить громкость: %s", exc)
        else:
            self._mixer.set_volume(sink, original)
