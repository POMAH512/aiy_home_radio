"""Индикация состояния на светодиоде.

Чистая логика (состояние -> шаблон мигания) отделена от «железа»: класс
:class:`LedIndicator` управляет любым объектом с методами ``on()``/``off()``
(например ``gpiozero.LED``), задавая шаблон по текущему состоянию.

Состояния и шаблоны:

- ``radio``        - ровный свет;
- ``playlist``     - медленная пульсация;
- ``paused``       - выключен;
- ``buffering``    - частое мигание;
- ``no_net``/AP    - тройное мигание;
- ``announcement`` - ровный яркий свет;
- ``error``        - очень частое мигание.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

log = logging.getLogger(__name__)

STATE_RADIO = "radio"
STATE_PLAYLIST = "playlist"
STATE_PAUSED = "paused"
STATE_BUFFERING = "buffering"
STATE_NO_NET = "no_net"
STATE_ANNOUNCEMENT = "announcement"
STATE_ERROR = "error"


@dataclass(frozen=True)
class Pattern:
    """Шаблон свечения: времена включения/выключения и число вспышек.

    ``repeats`` - сколько раз мигнуть за цикл (``0`` = бесконечно ровно);
    ``brightness`` - целевая яркость (для PWM-светодиодов).
    """

    on_time: float
    off_time: float
    repeats: int = 0
    brightness: float = 1.0
    long_off: float = 0.0  # пауза после цикла вспышек (для тройного мигания)


#: Шаблоны по состояниям.
PATTERNS: Dict[str, Pattern] = {
    STATE_RADIO: Pattern(on_time=1.0, off_time=0.0),
    STATE_PLAYLIST: Pattern(on_time=1.0, off_time=1.0),
    STATE_PAUSED: Pattern(on_time=0.0, off_time=1.0, brightness=0.0),
    STATE_BUFFERING: Pattern(on_time=0.1, off_time=0.1),
    STATE_NO_NET: Pattern(on_time=0.1, off_time=0.1, repeats=3, long_off=1.5),
    STATE_ANNOUNCEMENT: Pattern(on_time=1.0, off_time=0.0, brightness=1.0),
    STATE_ERROR: Pattern(on_time=0.05, off_time=0.05),
}


def state_from_status(
    status: Optional[Dict[str, object]] = None,
    source: str = "radio",
    has_network: bool = True,
    announcing: bool = False,
    error: bool = False,
    buffering: bool = False,
) -> str:
    """Определяет состояние индикации по статусу MPD и флагам приложения.

    Приоритет: ошибка > объявление > нет сети > буферизация > пауза >
    источник (playlist/radio).
    """
    if error:
        return STATE_ERROR
    if announcing:
        return STATE_ANNOUNCEMENT
    if not has_network:
        return STATE_NO_NET
    if buffering:
        return STATE_BUFFERING

    state = str((status or {}).get("state", "stop"))
    if state != "play":
        return STATE_PAUSED
    return STATE_PLAYLIST if source == "playlist" else STATE_RADIO


def pattern_for(state: str) -> Pattern:
    """Шаблон для состояния (по умолчанию - выключен)."""
    return PATTERNS.get(state, PATTERNS[STATE_PAUSED])


class LedIndicator:
    """Управляет светодиодом по текущему состоянию (в отдельном потоке)."""

    def __init__(
        self,
        led,
        state_provider: Callable[[], str],
        tick: float = 0.05,
        feedback: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._led = led
        self._state_provider = state_provider
        self._tick = tick
        self._feedback = feedback
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Запускает фоновый поток индикации."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="led", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Останавливает поток и гасит светодиод."""
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._safe_off()

    def _feedback_active(self) -> bool:
        """True, пока LED занят слоем жестов (ошибка колбэка = «не занят»)."""
        if self._feedback is None:
            return False
        try:
            return bool(self._feedback())
        except Exception:  # noqa: BLE001 - сломанный колбэк не должен ронять поток
            return False

    def _loop(self) -> None:
        while self._running:
            if self._feedback_active():
                # Жест сам управляет LED - не перетираем вспышки отклика.
                self._sleep_changed(lambda: False, self._tick)
                continue
            state = self._state_provider()
            pattern = pattern_for(state)
            self._play_pattern(
                pattern,
                lambda: self._feedback_active() or self._state_provider() != state,
            )

    def _play_pattern(self, pattern: Pattern, changed: Callable[[], bool]) -> None:
        """Проигрывает один цикл шаблона, пока состояние не изменится."""
        if pattern.off_time <= 0 and pattern.repeats == 0:
            # Ровный свет.
            self._safe_on(pattern.brightness)
            self._sleep_changed(changed, self._tick)
            return

        if pattern.on_time <= 0 and pattern.off_time > 0 and pattern.repeats == 0:
            # Ровно выключен.
            self._safe_off()
            self._sleep_changed(changed, self._tick)
            return

        if pattern.repeats > 0:
            for _ in range(pattern.repeats):
                if changed() or not self._running:
                    return
                self._safe_on(pattern.brightness)
                if self._sleep_changed(changed, pattern.on_time):
                    return
                self._safe_off()
                if self._sleep_changed(changed, pattern.off_time):
                    return
            self._sleep_changed(changed, pattern.long_off)
            return

        # Бесконечное мигание.
        self._safe_on(pattern.brightness)
        if self._sleep_changed(changed, pattern.on_time):
            return
        self._safe_off()
        self._sleep_changed(changed, pattern.off_time)

    def _sleep_changed(self, changed: Callable[[], bool], seconds: float) -> bool:
        """Спит короткими интервалами; ``True``, если состояние изменилось."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not self._running or changed():
                return True
            time.sleep(min(self._tick, max(0.0, deadline - time.monotonic())))
        return not self._running or changed()

    def _safe_on(self, brightness: float) -> None:
        try:
            if brightness < 1.0 and hasattr(self._led, "value"):
                self._led.value = brightness
            else:
                self._led.on()
        except Exception:  # noqa: BLE001 - железо может отваливаться
            pass

    def _safe_off(self) -> None:
        try:
            self._led.off()
        except Exception:  # noqa: BLE001
            pass
