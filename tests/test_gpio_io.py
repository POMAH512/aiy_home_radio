"""Тесты GPIO-кнопки/LED (fakes only: без реального GPIO и MPD).

Покрывают: разбор кликов, удержание (громкость/выключение), отображение
состояния для LED, запуск сервиса :func:`radio.gpio_io.run` с инъекцией
фиктивного «железа» и индикатор :class:`radio.led.LedIndicator`.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import pytest

from radio import gpio_io, led as led_mod
from radio.config import Config, GPIOConfig
from radio.gpio_io import GESTURES, GestureController


# --- фиктивное «железо» ---------------------------------------------------

class FakeButton:
    def __init__(self, pressed: bool = True) -> None:
        self.when_pressed = None
        self.when_released = None
        self.when_held = None
        self.is_pressed = pressed
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class FakeLED:
    def __init__(self) -> None:
        self.on_calls = 0
        self.off_calls = 0
        self.closed = 0
        self.value = None

    def on(self) -> None:
        self.on_calls += 1

    def off(self) -> None:
        self.off_calls += 1

    def close(self) -> None:
        self.closed += 1


class FakeMPD:
    def __init__(self, state: str = "stop") -> None:
        self._state = state

    def status(self):
        return {"state": self._state}


class RaisingMPD:
    def status(self):
        raise RuntimeError("MPD недоступен")


class FakeController:
    """Фиксирует вызовы жестов и отдаёт минимальные сигналы для LED."""

    def __init__(self) -> None:
        self.calls = []
        self.source = "radio"
        self.mpd = FakeMPD()
        self._announcing = False

    def is_announcing(self) -> bool:
        return self._announcing

    def beep(self) -> None:
        self.calls.append("beep")

    def play_pause(self) -> None:
        self.calls.append("play_pause")

    def next(self) -> None:
        self.calls.append("next")

    def toggle_source(self) -> None:
        self.calls.append("toggle_source")

    def volume_step(self, delta: int) -> int:
        self.calls.append(("volume_step", delta))
        return 50

    def speak_volume(self) -> None:
        self.calls.append("speak_volume")

    def poweroff(self) -> None:
        self.calls.append("poweroff")


class _Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _gesture(
    controller,
    config: Optional[GPIOConfig] = None,
    clock=None,
    button_factory=None,
    **kwargs,
) -> GestureController:
    return GestureController(
        controller,
        config or GPIOConfig(),
        button_factory=button_factory or (lambda: FakeButton()),
        clock=clock or (lambda: 0.0),
        sleep=kwargs.pop("sleep", lambda _s: None),
        **kwargs,
    )


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# --- разбор кликов --------------------------------------------------------

@pytest.mark.parametrize("clicks, action", sorted(GESTURES.items()))
def test_click_resolution(clicks: int, action: str) -> None:
    """1/2/3 нажатия → play_pause/next/toggle_source."""
    controller = FakeController()
    gesture = _gesture(controller)
    try:
        gesture._click_count = clicks
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == [action]


def test_gesture_table_has_no_prev() -> None:
    """Таблица жестов: 1 play/pause, 2 next, 3 источник; жеста «назад» нет."""
    assert GESTURES == {1: "play_pause", 2: "next", 3: "toggle_source"}
    assert 4 not in GESTURES


def test_click_unknown_count_is_noop() -> None:
    controller = FakeController()
    gesture = _gesture(controller)
    try:
        gesture._click_count = 4
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == []


def test_release_accrues_clicks_in_window() -> None:
    """Короткие нажатия копятся и продлевают окно ``click_window``."""
    controller = FakeController()
    gesture = _gesture(controller, GPIOConfig(click_window=5.0))
    try:
        gesture._on_press()
        # Бип уходит в фон (событийный поток кнопки не блокируется) — ждём его.
        assert _wait_until(lambda: controller.calls == ["beep"])
        gesture._on_release()
        first_timer = gesture._click_timer
        assert gesture._click_count == 1 and first_timer is not None

        gesture._on_press()
        gesture._on_release()
        assert gesture._click_count == 2
        assert gesture._click_timer is not first_timer  # окно перезапущено
    finally:
        gesture.close()


# --- удержание ------------------------------------------------------------

def test_hold_short_speaks_volume() -> None:
    controller = FakeController()
    clock = _Clock()
    gesture = _gesture(controller, GPIOConfig(poweroff_hold=30.0), clock=clock)
    try:
        gesture._on_press()
        clock.t += 5.0
        gesture._on_held()
        gesture._on_release()
    finally:
        gesture.close()
    assert "speak_volume" in controller.calls
    assert "poweroff" not in controller.calls


def test_hold_long_powers_off() -> None:
    controller = FakeController()
    clock = _Clock()
    gesture = _gesture(controller, GPIOConfig(poweroff_hold=30.0), clock=clock)
    try:
        gesture._on_press()
        clock.t += 31.0
        gesture._on_held()
        gesture._on_release()
    finally:
        gesture.close()
    assert "poweroff" in controller.calls
    assert "speak_volume" not in controller.calls


# --- разгон громкости: предохранители ------------------------------------

def test_ramp_stops_when_button_released() -> None:
    """Потерянное отпускание не крутит разгон вечно: кнопка читается."""
    controller = FakeController()
    button = FakeButton(pressed=True)

    def fake_sleep(_seconds: float) -> None:
        button.is_pressed = False  # физически отпущена

    gesture = _gesture(controller, button_factory=lambda: button, sleep=fake_sleep)
    try:
        gesture._on_held()
        assert _wait_until(lambda: not gesture._ramping)
        steps = [c for c in controller.calls if isinstance(c, tuple)]
        assert len(steps) == 1  # один шаг и останов по отпусканию
        assert steps[0][0] == "volume_step"
    finally:
        gesture.close()


def test_ramp_stops_at_time_limit() -> None:
    """Даже если кнопка «нажата», разгон ограничен ramp_max_seconds."""
    controller = FakeController()
    clock = _Clock(100.0)

    def fake_sleep(_seconds: float) -> None:
        clock.t += 31.0

    gesture = _gesture(
        controller,
        clock=clock,
        button_factory=lambda: FakeButton(pressed=True),
        sleep=fake_sleep,
        ramp_max_seconds=30.0,
    )
    try:
        gesture._on_held()
        assert _wait_until(lambda: not gesture._ramping)
        steps = [c for c in controller.calls if isinstance(c, tuple)]
        assert len(steps) == 1
    finally:
        gesture.close()


def test_ramp_logs_start_first_step_and_finish(caplog) -> None:
    controller = FakeController()
    button = FakeButton(pressed=True)

    def fake_sleep(_seconds: float) -> None:
        button.is_pressed = False

    gesture = _gesture(controller, button_factory=lambda: button, sleep=fake_sleep)
    try:
        with caplog.at_level(logging.INFO):
            gesture._on_held()
            _wait_until(lambda: not gesture._ramping)
    finally:
        gesture.close()
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "разгон громкости начат" in text
    assert "первый шаг" in text
    assert "разгон громкости завершён (отпущена)" in text
    assert "итоговая громкость" in text


def test_close_stops_ramp() -> None:
    """close() сбрасывает разгон ДО закрытия устройств."""
    controller = FakeController()
    button = FakeButton(pressed=True)
    gesture = _gesture(
        controller,
        button_factory=lambda: button,
        sleep=lambda _s: time.sleep(0.001),
    )
    gesture._on_held()
    gesture.close()
    assert _wait_until(lambda: not gesture._ramping)
    assert button.closed == 1


# --- окно отклика LED ----------------------------------------------------

def test_feedback_active_window() -> None:
    clock = _Clock(100.0)
    gesture = _gesture(FakeController(), clock=clock)
    try:
        assert gesture.feedback_active() is False
        gesture._on_press()
        assert gesture.feedback_active() is True
    finally:
        # close() дожидается фоновой вспышки: она тоже продлевает окно отклика,
        # поэтому закрываемся ДО сдвига часов (иначе окно окажется «живым»).
        gesture.close()
    clock.t += 1.0  # окно давно истекло
    assert gesture.feedback_active() is False


def test_on_press_flashes_once() -> None:
    fake_led = FakeLED()
    gesture = GestureController(
        FakeController(),
        GPIOConfig(),
        button_factory=lambda: FakeButton(),
        led_factory=lambda: fake_led,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    try:
        gesture._on_press()
    finally:
        gesture.close()
    assert fake_led.on_calls == 1 and fake_led.off_calls == 1


@pytest.mark.parametrize("clicks", [1, 2, 3])
def test_resolve_clicks_flashes_count_times(clicks: int) -> None:
    controller = FakeController()
    fake_led = FakeLED()
    gesture = GestureController(
        controller,
        GPIOConfig(),
        button_factory=lambda: FakeButton(),
        led_factory=lambda: fake_led,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    try:
        gesture._click_count = clicks
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == [GESTURES[clicks]]
    assert fake_led.on_calls == clicks
    assert fake_led.off_calls == clicks


# --- отображение состояния для LED ---------------------------------------

def test_state_provider_mapping() -> None:
    controller = FakeController()
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True
    )

    controller.mpd = FakeMPD("play")
    controller.source = "radio"
    assert provider() == led_mod.STATE_RADIO

    controller.source = "playlist"
    assert provider() == led_mod.STATE_PLAYLIST

    controller.mpd = FakeMPD("pause")
    assert provider() == led_mod.STATE_PAUSED

    controller.mpd = FakeMPD("stop")
    assert provider() == led_mod.STATE_PAUSED

    controller.mpd = FakeMPD("play")
    controller._announcing = True
    assert provider() == led_mod.STATE_ANNOUNCEMENT


def test_state_provider_no_net() -> None:
    controller = FakeController()
    controller.mpd = FakeMPD("play")
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: False
    )
    assert provider() == led_mod.STATE_NO_NET


def test_state_provider_announcing_overrides_no_net() -> None:
    controller = FakeController()
    controller._announcing = True
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: False
    )
    assert provider() == led_mod.STATE_ANNOUNCEMENT


def test_state_provider_exception_is_paused() -> None:
    controller = FakeController()
    controller.mpd = RaisingMPD()  # type: ignore[assignment]
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True
    )
    assert provider() == led_mod.STATE_PAUSED


def test_state_provider_explicit_announcing_callable() -> None:
    controller = FakeController()
    controller.mpd = FakeMPD("play")
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True, announcing=lambda: True
    )
    assert provider() == led_mod.STATE_ANNOUNCEMENT


def test_state_provider_without_announcing_signal() -> None:
    """Контроллер без ``is_announcing`` — просто нет объявления, без падения."""
    class Bare:
        def __init__(self) -> None:
            self.source = "radio"
            self.mpd = FakeMPD("play")

    provider = gpio_io.make_state_provider(Bare(), GPIOConfig(), net_check=lambda: True)
    assert provider() == led_mod.STATE_RADIO


def test_default_has_network_returns_bool() -> None:
    assert isinstance(gpio_io.default_has_network(timeout=0.1), bool)


# --- run(): уважение gpio.enabled и сборка сервиса -----------------------

def test_run_disabled_does_not_touch_gpio(quiet_logging) -> None:
    """``gpio.enabled=false`` → 0 и НИ ОДНОЙ фабрики GPIO не вызвано."""
    cfg = Config()
    cfg.gpio.enabled = False

    def boom(*_a, **_k):
        raise AssertionError("GPIO не должен трогаться при enabled=false")

    result = gpio_io.run(
        cfg.gpio,
        app_config=cfg,
        controller_factory=boom,
        button_factory=boom,
        led_factory=boom,
    )
    assert result == 0
    assert quiet_logging == ["gpio"]  # логирование настраивается и здесь


def _run_enabled(cfg, controller, **kwargs):
    indicators = []

    class RecordingIndicator:
        def __init__(self, device, provider, feedback=None):
            self.device = device
            self.provider = provider
            self.feedback = feedback
            self.started = 0
            self.stopped = 0
            indicators.append(self)

        def start(self):
            self.started += 1

        def stop(self):
            self.stopped += 1

    result = gpio_io.run(
        cfg.gpio,
        app_config=cfg,
        controller_factory=lambda _c: controller,
        indicator_factory=RecordingIndicator,
        **kwargs,
    )
    return result, indicators


@pytest.fixture
def quiet_logging(monkeypatch):
    """Не даём тестам писать в настоящий data/logs/gpio.log."""
    calls = []
    monkeypatch.setattr(
        gpio_io.logsetup, "setup_logging", lambda cfg, name: calls.append(name)
    )
    return calls


def test_run_enabled_wires_one_shared_led_and_closes(quiet_logging) -> None:
    cfg = Config()
    cfg.gpio.enabled = True
    controller = FakeController()
    fake_led = FakeLED()
    fake_button = FakeButton()
    led_creations = []

    def led_factory():
        led_creations.append(1)
        return fake_led

    result, indicators = _run_enabled(
        cfg,
        controller,
        button_factory=lambda: fake_button,
        led_factory=led_factory,
        iterations=1,
        sleep=lambda _s: None,
    )

    assert result == 0
    assert len(led_creations) == 1  # ровно один LED
    assert len(indicators) == 1
    indicator = indicators[0]
    assert indicator.device is fake_led  # индикатор и жесты делят один LED
    assert indicator.started == 1 and indicator.stopped == 1
    assert callable(indicator.feedback)  # индикатор уступает окну отклика
    assert indicator.feedback() is False  # вне жеста LED не «занят»
    assert fake_button.when_pressed is not None  # жесты подключены к кнопке
    assert fake_button.closed == 1  # ресурсы освобождены


def test_run_configures_logging(quiet_logging) -> None:
    """run() настраивает лог ``gpio`` через logsetup."""
    cfg = Config()
    cfg.gpio.enabled = True
    result, _ = _run_enabled(
        cfg,
        FakeController(),
        button_factory=lambda: FakeButton(),
        led_factory=lambda: FakeLED(),
        iterations=1,
        sleep=lambda _s: None,
    )
    assert result == 0
    assert quiet_logging == ["gpio"]


def test_run_enabled_closes_on_keyboard_interrupt(quiet_logging) -> None:
    cfg = Config()
    cfg.gpio.enabled = True
    controller = FakeController()

    def interrupting_sleep(_seconds):
        raise KeyboardInterrupt

    result, indicators = _run_enabled(
        cfg,
        controller,
        button_factory=lambda: FakeButton(),
        led_factory=lambda: FakeLED(),
        sleep=interrupting_sleep,
    )

    assert result == 0
    assert indicators[0].stopped == 1  # индикатор остановлен в finally


# --- LedIndicator ---------------------------------------------------------

def test_led_indicator_start_stop() -> None:
    fake_led = FakeLED()
    indicator = led_mod.LedIndicator(
        fake_led, lambda: led_mod.STATE_RADIO, tick=0.01
    )
    indicator.start()
    time.sleep(0.06)
    indicator.stop()

    assert fake_led.on_calls >= 1  # ровный свет radio
    assert fake_led.off_calls >= 1  # погашен при stop()


def test_led_indicator_paused_is_off() -> None:
    fake_led = FakeLED()
    indicator = led_mod.LedIndicator(
        fake_led, lambda: led_mod.STATE_PAUSED, tick=0.01
    )
    indicator.start()
    time.sleep(0.04)
    indicator.stop()

    assert fake_led.on_calls == 0


def test_led_indicator_feedback_true_skips_led() -> None:
    """Пока окно отклика жеста активно, индикатор LED не трогает."""
    fake_led = FakeLED()
    indicator = led_mod.LedIndicator(
        fake_led,
        lambda: led_mod.STATE_RADIO,
        tick=0.01,
        feedback=lambda: True,
    )
    indicator.start()
    time.sleep(0.06)
    indicator.stop()

    assert fake_led.on_calls == 0
    assert fake_led.off_calls == 1  # только гашение в stop()


def test_led_indicator_feedback_false_touches_led() -> None:
    fake_led = FakeLED()
    indicator = led_mod.LedIndicator(
        fake_led,
        lambda: led_mod.STATE_RADIO,
        tick=0.01,
        feedback=lambda: False,
    )
    indicator.start()
    time.sleep(0.05)
    indicator.stop()

    assert fake_led.on_calls >= 1


def test_led_indicator_broken_feedback_behaves_normally() -> None:
    """Исключение в колбэке отклика = «не занято» (как без колбэка)."""

    def boom() -> bool:
        raise RuntimeError("сбой")

    fake_led = FakeLED()
    indicator = led_mod.LedIndicator(
        fake_led, lambda: led_mod.STATE_RADIO, tick=0.01, feedback=boom
    )
    indicator.start()
    time.sleep(0.05)
    indicator.stop()

    assert fake_led.on_calls >= 1


def test_pattern_for_states() -> None:
    assert led_mod.pattern_for(led_mod.STATE_RADIO).off_time == 0.0
    assert led_mod.pattern_for("нет-такого") is led_mod.PATTERNS[led_mod.STATE_PAUSED]
