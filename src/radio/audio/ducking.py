"""Общий рефкаунт ducking для sink-input (музыки) на время объявлений.

Вложенные приглушения (бип во время объявления, два объявления подряд) не
должны снимать приглушение преждевременно. Поэтому исходная громкость читается
ОДИН раз на переходе ``0 → 1`` и восстанавливается ОДИН раз на ``1 → 0``;
промежуточные входы/выходы только меняют счётчик.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from .mixer import PulseMixer

log = logging.getLogger(__name__)


class AnnouncingFlag:
    """Рефкаунт «идёт объявление» для LED и порядка пауза/duck.

    Вложенные объявления (например, бип/фраза внутри другого объявления) не
    сбрасывают флаг раньше времени. Исключения блока не подавляются: флаг лишь
    гарантированно снимается на выходе.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._depth = 0

    @property
    def active(self) -> bool:
        with self._lock:
            return self._depth > 0

    @property
    def depth(self) -> int:
        with self._lock:
            return self._depth

    def __enter__(self) -> "AnnouncingFlag":
        with self._lock:
            self._depth += 1
        return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            if self._depth > 0:
                self._depth -= 1


class MusicPauser:
    """Пауза MPD на время объявления: ТОЛЬКО локальный плейлист.

    Поведение один-в-один с прежним ``control._with_pause``:

    - живой поток (``source() == "radio"``) не паузим — ICY-сервер рвёт
      соединение;
    - паузу ставим только если MPD сейчас в состоянии ``play``;
    - возобновляем только если сами паузили (был ``play``);
    - любые ошибки MPD логируются и не пробрасываются.
    """

    def __init__(self, transport: Any, source: Callable[[], str]) -> None:
        self._transport = transport
        self._source = source
        self._lock = threading.RLock()
        self._depth = 0
        self._paused = False

    def __enter__(self) -> "MusicPauser":
        with self._lock:
            self._depth += 1
            if self._depth > 1:
                # Вложенное объявление: первый вход уже решил про паузу,
                # иначе его флаг был бы затёрт и музыка не вернулась бы.
                return self
            try:
                pause_mpd = self._source() != "radio"
            except Exception as exc:  # noqa: BLE001 - источник может быть недоступен
                log.debug("Не удалось определить источник для паузы: %s", exc)
                pause_mpd = False
            if not pause_mpd:
                return self
            try:
                was_playing = (self._transport.status() or {}).get("state") == "play"
            except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
                log.debug("Не удалось узнать состояние MPD: %s", exc)
                was_playing = False
            self._paused = bool(was_playing)
            if was_playing:
                try:
                    self._transport.pause()
                except Exception as exc:  # noqa: BLE001
                    log.debug("Не удалось поставить MPD на паузу: %s", exc)
            return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            if self._depth <= 0:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            if not self._paused:
                return
            self._paused = False
            try:
                self._transport.play()
            except Exception as exc:  # noqa: BLE001
                log.debug("Не удалось возобновить MPD: %s", exc)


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
            # Кастомный колбэк может писать в другой пульт — проверить нечем.
            return
        self._mixer.set_volume(sink, original)
        self._verify_restore(sink, original)

    def _verify_restore(self, sink: int, expected: int) -> None:
        """Проверяет, что громкость реально вернулась, и повторяет попытку.

        Один раз на устройстве поток MPD остался на ``duck_level`` (0): музыка
        играет, но её не слышно, а UI показывает прежнюю громкость. Повтор
        дешёвый и лечит гонку с пересозданием sink-input.
        """
        try:
            actual = self._mixer.get_volume(sink)
        except Exception as exc:  # noqa: BLE001 - проверка не критична
            log.debug("Ducking: не удалось перечитать громкость: %s", exc)
            return
        if actual is None or int(actual) == int(expected):
            return
        log.warning(
            "Ducking: громкость не вернулась (%s вместо %s) — повтор",
            actual,
            expected,
        )
        try:
            self._mixer.set_volume(sink, expected)
        except Exception as exc:  # noqa: BLE001 - уже нечего терять
            log.warning("Ducking: повтор не удался: %s", exc)
