"""Кнопка и светодиод на GPIO (gpiozero) с распознаванием жестов.

Железо: ``Button(pin, hold_time=0.7, bounce_time=0.05)`` + ``LED(pin)``.
Жесты:

- 1 короткое нажатие — play/pause;
- 2 — следующий;
- 3 — предыдущий;
- 4 — переключение источника радио <-> плейлист;
- длинное нажатие — плавная регулировка громкости (направление чередуется
  от нажатия к нажатию), на отпускании громкость озвучивается;
- удержание 30 с и более — «Выключаюсь» и выключение питания.

На каждое нажатие — короткий бип.

gpiozero импортируется лениво, а фабрики кнопки/светодиода вынесены в
параметры, поэтому модуль тестируется с фиктивным «железом».
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from .config import GPIOConfig

log = logging.getLogger(__name__)

#: Количество коротких нажатий -> имя действия.
GESTURES = {
    1: "play_pause",
    2: "next",
    3: "prev",
    4: "toggle_source",
}


class GestureController:
    """Преобразует события кнопки в вызовы :class:`~radio.control.Controller`."""

    def __init__(
        self,
        controller,
        config: Optional[GPIOConfig] = None,
        button_factory: Optional[Callable[[], object]] = None,
        led_factory: Optional[Callable[[], object]] = None,
        clock: Callable[[], float] = time.monotonic,
        volume_step: int = 5,
    ) -> None:
        self.controller = controller
        self.config = config or GPIOConfig()
        self.volume_step = volume_step
        self._clock = clock
        self._button = button_factory() if button_factory else self._default_button()
        self._led = led_factory() if led_factory else None

        self._lock = threading.Lock()
        self._click_count = 0
        self._click_timer: Optional[threading.Timer] = None
        self._pressed_at = 0.0
        self._held = False
        self._ramping = False
        self._ramp_direction = 1  # чередуется на каждом длинном нажатии

        self._wire_events()

    # --- «железо» --------------------------------------------------------

    def _default_button(self):
        """Кнопка на реальном GPIO (gpiozero импортируется лениво)."""
        from gpiozero import Button

        return Button(
            self.config.button_pin,
            hold_time=self.config.hold_time,
            bounce_time=self.config.bounce_time,
        )

    def _wire_events(self) -> None:
        if hasattr(self._button, "when_pressed"):
            self._button.when_pressed = self._on_press
        if hasattr(self._button, "when_released"):
            self._button.when_released = self._on_release
        if hasattr(self._button, "when_held"):
            self._button.when_held = self._on_held

    # --- обработчики -----------------------------------------------------

    def _on_press(self) -> None:
        """Нажатие: бип и отметка времени."""
        self.controller.beep()
        with self._lock:
            self._pressed_at = self._clock()
            self._held = False

    def _on_held(self) -> None:
        """Длинное нажатие: старт регулировки громкости."""
        with self._lock:
            if self._held:
                return
            self._held = True
            self._ramp_direction *= -1
            direction = self._ramp_direction
            self._ramping = True
        threading.Thread(
            target=self._ramp_volume, args=(direction,), name="volume-ramp", daemon=True
        ).start()

    def _on_release(self) -> None:
        """Отпускание: завершение удержания либо учёт короткого клика."""
        with self._lock:
            held = self._held
            self._held = False
            self._ramping = False
            duration = self._clock() - self._pressed_at

        if held:
            if duration >= self.config.poweroff_hold:
                self.controller.poweroff()
            else:
                self.controller.speak_volume()
            return

        with self._lock:
            self._click_count += 1
            if self._click_timer is not None:
                self._click_timer.cancel()
            self._click_timer = threading.Timer(self.config.click_window, self._resolve_clicks)
            self._click_timer.daemon = True
            self._click_timer.start()

    def _resolve_clicks(self) -> None:
        """Разбирает накопленные короткие нажатия в жест."""
        with self._lock:
            count = self._click_count
            self._click_count = 0
            self._click_timer = None

        action = GESTURES.get(count)
        if action is None:
            return
        getattr(self.controller, action)()

    def _ramp_volume(self, direction: int) -> None:
        """Плавно меняет громкость, пока кнопка удерживается."""
        while True:
            with self._lock:
                if not self._ramping:
                    return
            self.controller.volume_step(direction * self.volume_step)
            time.sleep(0.4)

    # --- вспомогательное -------------------------------------------------

    def flash(self, times: int = 3, interval: float = 0.05) -> None:
        """Быстро мигает светодиодом при нажатии (если LED задан)."""
        if self._led is None:
            return
        for _ in range(times):
            self._led.on()
            time.sleep(interval)
            self._led.off()
            time.sleep(interval)

    def close(self) -> None:
        """Освобождает ресурсы GPIO."""
        if self._click_timer is not None:
            self._click_timer.cancel()
        for device in (self._button, self._led):
            if device is not None and hasattr(device, "close"):
                try:
                    device.close()
                except Exception:  # noqa: BLE001
                    pass


def run(config: Optional[GPIOConfig] = None) -> None:
    """Собирает контроллер и кнопку, затем ждёт событий до остановки."""
    from .config import load_config
    from .control import RadioController

    app_config = load_config()
    gpio_config = config or app_config.gpio
    controller = RadioController(app_config)
    gesture = GestureController(
        controller, gpio_config, volume_step=app_config.audio.volume_step
    )
    log.info("GPIO-контроллер запущен (button=%s)", gpio_config.button_pin)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        gesture.close()
