"""Кнопка и светодиод на GPIO (gpiozero) с распознаванием жестов.

Железо: ``Button(pin, hold_time=0.7, bounce_time=0.05)`` + ``LED(pin)``.
Жесты:

- 1 короткое нажатие — play/pause;
- 2 — следующий;
- 3 — переключение источника радио <-> плейлист;
- длинное нажатие — плавная регулировка громкости (направление чередуется
  от нажатия к нажатию), на отпускании громкость озвучивается;
- удержание 30 с и более — «Выключаюсь» и выключение питания.

На нажатие — короткий бип и вспышка. Бип/вспышку НЕ выполняем прямо в колбэке
кнопки: gpiozero/RPi.GPIO вызывают ``when_pressed``/``when_released`` в одном
общем событийном потоке, поэтому блокирующий бип (ffprobe+pactl+ffmpeg) задержал
бы ``when_released`` и потерял быстрые нажатия. Обратная связь уходит в
отдельный демон-поток (см. :meth:`GestureController._submit_feedback`).

Модуль — точка входа юнита ``radio-gpio``: :func:`run` создаёт ОДИН ``LED``
(общий для обратной связи жестов и для :class:`radio.led.LedIndicator`),
запускает индикатор и блокируется; при ``gpio.enabled=false`` не трогает GPIO.

gpiozero импортируется лениво, а фабрики кнопки/светодиода вынесены в
параметры, поэтому модуль тестируется с фиктивным «железом».
"""

from __future__ import annotations

import logging
import queue
import socket
import sys
import threading
import time
from typing import Callable, Optional

from . import led
from . import logsetup
from .config import GPIOConfig

log = logging.getLogger(__name__)

#: Адрес для проверки маршрута: UDP-``connect`` пакетов не отправляет.
_NET_PROBE_ADDR = ("8.8.8.8", 53)
#: Как часто перепроверять сеть в провайдере состояния LED (сек).
_NET_POLL_SECONDS = 5.0
#: Максимальная длительность разгона громкости (сек) — страховка от «залипания».
_RAMP_MAX_SECONDS = 30.0
#: Пауза между шагами разгона (сек).
_RAMP_INTERVAL = 0.4
#: Окно отклика LED после жеста (сек): индикатор в это время не трогает LED.
_FEEDBACK_SECONDS = 0.25
#: Длительность одной вспышки/паузы обратной связи (сек).
_FLASH_INTERVAL = 0.05
#: Сигнал остановки фонового потока обратной связи.
_FEEDBACK_STOP = object()

#: Количество коротких нажатий -> имя действия.
GESTURES = {
    1: "play_pause",
    2: "next",
    3: "toggle_source",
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
        ramp_max_seconds: float = _RAMP_MAX_SECONDS,
        ramp_interval: float = _RAMP_INTERVAL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.controller = controller
        self.config = config or GPIOConfig()
        self.volume_step = volume_step
        self.ramp_max_seconds = float(ramp_max_seconds)
        self.ramp_interval = float(ramp_interval)
        self._clock = clock
        self._sleep = sleep
        self._button = button_factory() if button_factory else self._default_button()
        self._led = led_factory() if led_factory else None

        self._lock = threading.Lock()
        self._click_count = 0
        self._click_timer: Optional[threading.Timer] = None
        self._pressed_at = 0.0
        self._held = False
        self._ramping = False
        self._ramp_direction = 1  # чередуется на каждом длинном нажатии
        #: До какого момента LED принадлежит слою жестов (индикатор уступает).
        self._feedback_until = 0.0
        #: Фон обратной связи: бип/вспышки идут ВНЕ потока кнопки (вместимость 1).
        self._feedback = queue.Queue(maxsize=1)
        self._feedback_thread: Optional[threading.Thread] = None
        self._feedback_lock = threading.Lock()
        self._closing = False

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
        """Нажатие: окно отклика, отметка времени и метка «не удерживается».

        Бип и вспышку здесь НЕ выполняем: этот колбэк идёт в единственном
        событийном потоке gpiozero/RPi.GPIO, поэтому блокирующий бип задержал бы
        ``when_released`` и потерял быстрые нажатия. Обратная связь уходит в
        :meth:`_submit_feedback` и играет в фоне.
        """
        self._set_feedback_until(self._clock() + _FEEDBACK_SECONDS)
        with self._lock:
            self._pressed_at = self._clock()
            self._held = False
        self._submit_feedback(self._press_feedback)

    def _press_feedback(self) -> None:
        """Бип и короткая вспышка на нажатие (выполняется в фоне)."""
        try:
            self.controller.beep()
        except Exception as exc:  # noqa: BLE001 - бип не должен ронять поток
            log.debug("GPIO: бип не сыграл: %s", exc)
        self.flash(1)  # визуальное подтверждение нажатия

    def _on_held(self) -> None:
        """Длинное нажатие: старт регулировки громкости (с пределом времени)."""
        with self._lock:
            if self._held:
                return
            self._held = True
            self._ramp_direction *= -1
            direction = self._ramp_direction
            self._ramping = True
            started = self._clock()
        log.info(
            "GPIO: разгон громкости начат (направление %+d), предел %.0f с",
            direction,
            self.ramp_max_seconds,
        )
        threading.Thread(
            target=self._ramp_volume,
            args=(direction, started),
            name="volume-ramp",
            daemon=True,
        ).start()

    def _on_release(self) -> None:
        """Отпускание: завершение удержания либо учёт короткого клика."""
        with self._lock:
            held = self._held
            self._held = False
            self._ramping = False  # ветка held не должна оставлять разгон
            duration = self._clock() - self._pressed_at

        if held:
            # Озвучку/выключение уводим в фон: синтез и проигрыш блокировали бы
            # событийный поток и теряли бы следующие нажатия.
            if duration >= self.config.poweroff_hold:
                self._submit_feedback(self.controller.poweroff)
            else:
                self._submit_feedback(self.controller.speak_volume)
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
        if action is not None:
            getattr(self.controller, action)()
        if count > 0:
            # Столько вспышек, сколько было нажатий (не больше 3) — в фоне.
            flashes = min(count, 3)
            self._submit_feedback(lambda: self.flash(flashes))

    def _button_pressed(self) -> bool:
        """Физически ли нажата кнопка (True, если прочитать нельзя)."""
        try:
            return bool(getattr(self._button, "is_pressed", True))
        except Exception:  # noqa: BLE001 - не смогли прочитать → считаем нажатой
            return True

    # --- фон обратной связи (бип/вспышки вне потока кнопки) ---------------

    def _submit_feedback(self, job: Callable[[], None]) -> None:
        """Ставит работу (бип/вспышку/озвучку) в фон, не блокируя поток кнопки.

        Очередь вмещает ОДНУ отложенную задачу: новый запрос вытесняет ещё не
        начатый старый, поэтому быстрые нажатия не копят бипы. Задачи играет
        единственный демон-поток, так что LED и аудио не пересекаются.
        """
        if self._closing:
            return
        try:
            self._feedback.put_nowait(job)
        except queue.Full:
            # Вытесняем ещё не начатую задачу (самая свежая — самая важная).
            try:
                self._feedback.get_nowait()
            except queue.Empty:
                pass
            try:
                self._feedback.put_nowait(job)
            except queue.Full:
                pass
        self._ensure_feedback_thread()

    def _ensure_feedback_thread(self) -> None:
        """Запускает фоновый поток обратной связи, если он ещё не бежит."""
        with self._feedback_lock:
            thread = self._feedback_thread
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._feedback_loop, name="gpio-feedback", daemon=True
            )
            self._feedback_thread = thread
            thread.start()

    def _feedback_loop(self) -> None:
        """Выполняет отложенные задачи, пока не придёт сигнал остановки."""
        while True:
            job = self._feedback.get()
            if job is _FEEDBACK_STOP:
                return
            try:
                job()
            except Exception as exc:  # noqa: BLE001 - обратная связь не критична
                log.debug("GPIO: обратная связь не отработала: %s", exc)

    def _ramp_volume(self, direction: int, started: Optional[float] = None) -> None:
        """Плавно меняет громкость, пока кнопка нажата и не истёк предел.

        Останавливается по ЛЮБОМУ условию: сброшен ``_ramping`` (отпускание/
        ``close``), кнопка физически отпущена, истёк ``ramp_max_seconds``.
        Предел и проверка кнопки страхуют от «вечного» разгона, если событие
        отпускания потеряно (тогда громкость уползала вниз).
        """
        start = self._clock() if started is None else started
        reason = "остановка"
        last_volume: Optional[int] = None
        first = True
        try:
            while True:
                with self._lock:
                    ramping = self._ramping
                if not ramping:
                    reason = "остановка"
                    break
                if not self._button_pressed():
                    reason = "отпущена"
                    break
                if self._clock() - start >= self.ramp_max_seconds:
                    reason = "предел"
                    break
                try:
                    last_volume = self.controller.volume_step(
                        direction * self.volume_step
                    )
                except Exception as exc:  # noqa: BLE001 - поток не должен падать
                    reason = "ошибка"
                    log.warning("GPIO: шаг разгона громкости не удался: %s", exc)
                    break
                if first:
                    log.info(
                        "GPIO: разгон — первый шаг (направление %+d), громкость %s",
                        direction,
                        last_volume,
                    )
                    first = False
                self._sleep(self.ramp_interval)
        finally:
            # Лог ДО сброса флага: наблюдатель, увидевший ``_ramping == False``,
            # гарантированно дождался записи «завершён» (иначе гонка с тестом).
            log.info(
                "GPIO: разгон громкости завершён (%s), итоговая громкость %s",
                reason,
                last_volume if last_volume is not None else "н/д",
            )
            with self._lock:
                self._ramping = False

    # --- обратная связь --------------------------------------------------

    def _set_feedback_until(self, until: float) -> None:
        """Продлевает окно, в котором LED принадлежит слою жестов."""
        try:
            with self._lock:
                if until > self._feedback_until:
                    self._feedback_until = until
        except Exception:  # noqa: BLE001
            pass

    def feedback_active(self) -> bool:
        """True, пока индикатор должен уступать LED слою жестов (не бросает)."""
        try:
            with self._lock:
                return self._clock() < self._feedback_until
        except Exception:  # noqa: BLE001
            return False

    def flash(self, times: int = 3, interval: float = _FLASH_INTERVAL,
              hold_until: Optional[float] = None) -> None:
        """Мигает светодиодом (если задан), удерживая окно отклика.

        ``hold_until`` — абсолютный момент (по ``clock``), до которого окно
        отклика продлевается после вспышек. Индикатор на это время LED не
        трогает, поэтому вспышки не затираются.
        """
        try:
            count = max(0, int(times))
        except (TypeError, ValueError):
            count = 0
        now = self._clock()
        self._set_feedback_until(now + 2 * interval * count + _FEEDBACK_SECONDS)
        if self._led is not None:
            try:
                for _ in range(count):
                    self._led.on()
                    self._sleep(interval)
                    self._led.off()
                    self._sleep(interval)
            except Exception as exc:  # noqa: BLE001 - железо может отваливаться
                log.debug("GPIO: вспышка LED не удалась: %s", exc)
        if hold_until is not None:
            self._set_feedback_until(hold_until)

    def close(self) -> None:
        """Освобождает ресурсы GPIO (сначала останавливает разгон и фон)."""
        with self._lock:
            self._ramping = False  # ДО закрытия устройств
            self._feedback_until = 0.0
        self._closing = True
        if self._feedback_thread is not None:
            # Сигнал в хвост очереди: уже поставленные задачи успевают сыграть,
            # затем поток завершается. Демон — не переживёт процесс в любом случае.
            try:
                self._feedback.put(_FEEDBACK_STOP, timeout=1.0)
            except queue.Full:
                pass
            self._feedback_thread.join(timeout=1.0)
            self._feedback_thread = None
        if self._click_timer is not None:
            self._click_timer.cancel()
        for device in (self._button, self._led):
            if device is not None and hasattr(device, "close"):
                try:
                    device.close()
                except Exception:  # noqa: BLE001
                    pass


def default_has_network(timeout: float = 0.5) -> bool:
    """Есть ли маршрут наружу (для ``no_net`` на LED).

    Дешёвая проверка: UDP-``connect`` (пакеты НЕ отправляются) — если ядро не
    может назначить маршрут/исходящий адрес, считаем сети нет. Полноценный
    мониторинг uplink'а делает отдельный юнит ``radio-inetmonitor``.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.connect(_NET_PROBE_ADDR)
            return bool(sock.getsockname()[0])
    except OSError:
        return False


def make_state_provider(
    controller,
    config: Optional[GPIOConfig] = None,
    *,
    net_check: Optional[Callable[[], bool]] = None,
    announcing: Optional[Callable[[], bool]] = None,
    clock: Callable[[], float] = time.monotonic,
    net_poll: float = _NET_POLL_SECONDS,
) -> Callable[[], str]:
    """Возвращает чистое НЕпадающее отображение «состояние → имя для LED».

    Приоритет как в :func:`radio.led.state_from_status`: объявление > нет сети >
    пауза > источник. Все сигналы берутся у ``controller`` (``mpd.status()``,
    ``source``, опциональный ``is_announcing()``); при отсутствии сигнала и при
    любом исключении возвращается ``paused`` — поток LED не должен падать.
    """
    check_net = net_check or default_has_network
    net_cache: dict = {"at": None, "ok": True}

    def _net_ok() -> bool:
        now = clock()
        last = net_cache["at"]
        if last is None or (now - last) >= net_poll:
            net_cache["at"] = now
            try:
                net_cache["ok"] = bool(check_net())
            except Exception:  # noqa: BLE001 - сбой проверки ≠ отсутствие сети
                net_cache["ok"] = True
        return bool(net_cache["ok"])

    def _announcing() -> bool:
        fn = announcing if announcing is not None else getattr(
            controller, "is_announcing", None
        )
        try:
            return bool(fn()) if callable(fn) else False
        except Exception:  # noqa: BLE001
            return False

    def provider() -> str:
        try:
            if _announcing():
                return led.STATE_ANNOUNCEMENT
            if not _net_ok():
                return led.STATE_NO_NET
            status = controller.mpd.status() or {}
            source = getattr(controller, "source", led.STATE_RADIO)
            return led.state_from_status(
                status, source=source, has_network=True, announcing=False
            )
        except Exception:  # noqa: BLE001 - LED никогда не роняем
            return led.STATE_PAUSED

    return provider


def _make_led(led_factory: Optional[Callable[[], object]], gpio_config: GPIOConfig):
    """Создаёт единственный ``LED`` (gpiozero импортируется лениво)."""
    if led_factory is not None:
        return led_factory()
    from gpiozero import LED

    return LED(gpio_config.led_pin)


def _safe_close(device) -> None:
    close = getattr(device, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - освобождение ресурсов не критично
            pass


def _idle(iterations: Optional[int], sleep: Callable[[float], None]) -> None:
    """Блокирующий цикл сервиса (``iterations`` — только для тестов)."""
    count = 0
    while iterations is None or count < iterations:
        sleep(1.0)
        count += 1


def run(
    config: Optional[GPIOConfig] = None,
    *,
    app_config=None,
    controller_factory: Optional[Callable[[object], object]] = None,
    button_factory: Optional[Callable[[], object]] = None,
    led_factory: Optional[Callable[[], object]] = None,
    indicator_factory: Optional[Callable[[object, Callable[[], str]], object]] = None,
    iterations: Optional[int] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Запускает сервис кнопки/LED и блокируется до остановки.

    При ``gpio.enabled=false`` НЕ трогает GPIO: пишет INFO и возвращает ``0``
    (dev-машины без gpiozero не падают). При включённом GPIO создаёт ОДИН
    ``LED``, общий для обратной связи жестов и для индикатора, запускает
    индикатор и корректно освобождает ресурсы по ``KeyboardInterrupt``.

    ``iterations``/``sleep`` нужны только тестам (не «крутиться» вечно).
    """
    from .control import RadioController
    from .config import load_config

    app_config = app_config or load_config()
    gpio_config = config or app_config.gpio

    # Логи в data/logs/gpio.log + stderr: по журналу видно, кто меняет громкость.
    logsetup.setup_logging(app_config, "gpio")

    if not getattr(gpio_config, "enabled", False):
        log.info("GPIO отключён (gpio.enabled=false) — кнопка и LED не запускаются")
        return 0

    controller = (controller_factory or RadioController)(app_config)
    led_device = None
    gesture = None
    indicator = None
    try:
        led_device = _make_led(led_factory, gpio_config)
        provider = make_state_provider(controller, gpio_config)
        # Один и тот же LED: обратная связь жестов + индикатор состояния
        # (индикатор переутверждает состояние каждый тик и УСТУПАЕТ, пока
        # feedback_active() истинно — вспышки жестов не затираются).
        gesture = GestureController(
            controller,
            gpio_config,
            button_factory=button_factory,
            led_factory=lambda: led_device,
            volume_step=getattr(app_config.audio, "volume_step", 5),
        )
        indicator = (indicator_factory or led.LedIndicator)(
            led_device, provider, feedback=gesture.feedback_active
        )
        indicator.start()
        log.info(
            "GPIO: служба запущена (button=%s, led=%s, ramp_max=%.0f с)",
            gpio_config.button_pin,
            gpio_config.led_pin,
            gesture.ramp_max_seconds,
        )
        _idle(iterations, sleep)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("GPIO: служба остановлена")
        if indicator is not None:
            try:
                indicator.stop()
            except Exception:  # noqa: BLE001
                pass
        if gesture is not None:
            gesture.close()
        elif led_device is not None:
            _safe_close(led_device)
    return 0


if __name__ == "__main__":  # pragma: no cover - точка входа сервиса
    sys.exit(run())
