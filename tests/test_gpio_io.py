"""Тесты GPIO-кнопки/LED (fakes only: без реального GPIO и MPD).

Покрывают: разбор кликов, удержание (громкость/выключение), отображение
состояния для LED, запуск сервиса :func:`radio.gpio_io.run` с инъекцией
фиктивного «железа» и индикатор :class:`radio.led.LedIndicator`.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from types import SimpleNamespace
from typing import Optional

import pytest

from radio import gpio_io
from radio import led as led_mod
from radio import stations as station_catalog
from radio.audio.lock import AudioLock
from radio.config import (
    PROJECT_ROOT,
    Config,
    GPIOConfig,
    _build_config,
)
from radio.gpio_io import GESTURES, GestureController

# --- фиктивное «железо» ---------------------------------------------------

class FakeButton:
    def __init__(self, pressed: bool = True) -> None:
        self.when_pressed = None
        self.when_released = None
        self.when_held = None
        self._pressed = pressed
        self.reads = 0
        self.closed = 0

    @property
    def is_pressed(self) -> bool:
        self.reads += 1
        return self._pressed

    @is_pressed.setter
    def is_pressed(self, value: bool) -> None:
        self._pressed = value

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


class FakeTimer:
    """Подменяет ``threading.Timer``: запоминает интервал и срабатывает вручную."""

    instances = []

    def __init__(self, interval, function) -> None:
        self.interval = interval
        self.function = function
        self.daemon = False
        self.cancelled = False
        FakeTimer.instances.append(self)

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        if not self.cancelled:
            self.function()


class FakeMPD:
    def __init__(self, state: str = "stop") -> None:
        self._state = state

    def status(self):
        return {"state": self._state}


class RaisingMPD:
    def status(self):
        raise RuntimeError("MPD недоступен")


class FakeStation:
    name = "Европа Плюс"


class FakeTTS:
    """Заглушка TTS: подготовка и проигрывание готовых фраз."""

    def __init__(self) -> None:
        self.prepared = []
        self.played = []

    def prepare(self, text):
        self.prepared.append(text)
        return "/tmp/%d.mp3" % len(self.prepared)

    def play_prepared(self, path, duck: bool = True):
        self.played.append((str(path), duck))


class FakeController:
    """Фиксирует вызовы жестов и отдаёт минимальные сигналы для LED."""

    def __init__(self) -> None:
        self.calls = []
        self.source = "radio"
        self.station = FakeStation()
        self.mpd = FakeMPD()
        self.tts = FakeTTS()
        self._announcing = False
        self.volume = 50
        self.target_label = "Мой плейлист"
        self.speak_error = False

    def is_announcing(self) -> bool:
        return self._announcing

    def player_status(self):
        """«Сырой» статус для LED: кнопка не должна трогать MPD напрямую."""
        return self.mpd.status()

    def prepare_phrase(self, text):
        return self.tts.prepare(text)

    def play_phrase(self, path, duck: bool = True):
        self.tts.play_prepared(path, duck=duck)

    def current_station(self):
        return self.station

    def source_target_label(self) -> str:
        return self.target_label

    def speak(self, text) -> None:
        if self.speak_error:
            raise RuntimeError("озвучка недоступна")
        self.calls.append(("speak", text))

    def beep(self) -> None:
        self.calls.append("beep")

    def play_pause(self) -> None:
        self.calls.append("play_pause")

    def next(self) -> None:
        self.calls.append("next")

    def toggle_source(self) -> None:
        self.calls.append("toggle_source")

    def speak_current(self) -> None:
        self.calls.append("speak_current")

    def volume_step(self, delta: int) -> int:
        self.calls.append(("volume_step", delta))
        self.volume += int(delta)
        return self.volume

    def speak_volume(self) -> None:
        self.calls.append("speak_volume")

    def poweroff(self) -> None:
        self.calls.append("poweroff")


class _Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeTone:
    """Фиксирует запуск/смену громкости/остановку тона."""

    def __init__(self, events=None) -> None:
        self.events = [] if events is None else events
        self.started = []
        self.volumes = []
        self.stopped = 0

    def start(self, volume=None) -> None:
        self.started.append(volume)
        self.events.append(("tone_start", volume))

    def set_volume(self, volume) -> None:
        self.volumes.append(volume)
        self.events.append(("tone_set_volume", volume))

    def stop(self) -> None:
        self.stopped += 1
        self.events.append(("tone_stop", None))


def _gesture(
    controller,
    config: Optional[GPIOConfig] = None,
    clock=None,
    button_factory=None,
    **kwargs,
) -> GestureController:
    # По умолчанию в тестах писк выключен: реальный BeepService не должен
    # запускать ffmpeg/pacat в фоне. Тесты писка передают beep_factory явно.
    kwargs.setdefault("beep_factory", lambda: None)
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

def test_gesture_controller_never_touches_mpd_directly() -> None:
    """Кнопка работает через порт: прямого доступа к ``controller.mpd`` нет."""
    controller = FakeController()
    del controller.mpd  # любое обращение к .mpd - AttributeError
    gesture = _gesture(controller)
    gesture._click_count = 1

    gesture._resolve_clicks()

    assert controller.calls  # жест отработал


def test_gesture_table_layout() -> None:
    """1 - следующий, 2 - пауза/играть, 3 - громкость ВВЕРХ, 4 - ВНИЗ."""
    assert GESTURES == {
        1: "next",
        2: "play_pause",
        3: "volume_up",
        4: "volume_down",
    }
    assert 5 not in GESTURES


def test_click_one_radio_next_and_speak_current() -> None:
    controller = FakeController()
    controller.source = "radio"
    gesture = _gesture(controller)
    try:
        gesture._click_count = 1
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == ["next", "speak_current"]


def test_click_one_playlist_next_without_announcement() -> None:
    controller = FakeController()
    controller.source = "playlist"
    gesture = _gesture(controller)
    try:
        gesture._click_count = 1
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == ["next"]


def test_click_two_is_play_pause() -> None:
    controller = FakeController()
    gesture = _gesture(controller)
    try:
        gesture._click_count = 2
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == ["play_pause"]


@pytest.mark.parametrize("clicks, delta", [(3, 5), (4, -5)])
def test_click_three_four_change_volume_and_speak(clicks, delta) -> None:
    """3 клика - громкость ВВЕРХ, 4 клика - ВНИЗ (с озвучкой)."""
    controller = FakeController()
    controller.volume = 40
    gesture = _gesture(controller)
    try:
        gesture._click_count = clicks
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == [("volume_step", delta), "speak_volume"]


def test_click_unknown_count_is_noop() -> None:
    controller = FakeController()
    gesture = _gesture(controller)
    try:
        gesture._click_count = 5
        gesture._resolve_clicks()
    finally:
        gesture.close()
    assert controller.calls == []


def test_release_accrues_clicks_in_window() -> None:
    """Короткие нажатия копятся и продлевают окно ``click_window``."""
    controller = FakeController()
    fake_led = FakeLED()
    gesture = _gesture(
        controller,
        GPIOConfig(click_window=5.0),
        led_factory=lambda: fake_led,
        beep_factory=lambda: None,
    )
    try:
        gesture._on_press()
        # На нажатии вспышка (писк в этом тесте выключен).
        assert _wait_until(lambda: fake_led.on_calls == 1)
        assert "beep" not in controller.calls
        gesture._on_release()
        first_timer = gesture._click_timer
        assert gesture._click_count == 1 and first_timer is not None

        gesture._on_press()
        gesture._on_release()
        assert gesture._click_count == 2
        assert gesture._click_timer is not first_timer  # окно перезапущено
    finally:
        gesture.close()


def test_config_click_window_default() -> None:
    """Окно серии по умолчанию - 0.7 с (успевает медленный второй клик)."""
    assert GPIOConfig().click_window == 0.7
    assert _build_config({}, PROJECT_ROOT).gpio.click_window == 0.7


def test_two_clicks_within_window_form_one_series(monkeypatch) -> None:
    """Второй клик через ~0.6 с (< 0.7) попадает в ту же серию → 2 клика."""
    FakeTimer.instances = []
    monkeypatch.setattr(gpio_io.threading, "Timer", FakeTimer)
    controller = FakeController()
    gesture = _gesture(controller, GPIOConfig(), beep_factory=lambda: None)
    try:
        gesture._on_press()
        gesture._on_release()
        assert gesture._click_count == 1
        first_timer = FakeTimer.instances[-1]
        assert first_timer.interval == 0.7

        # 0.6 с < 0.7: первый таймер ещё не сработал, второй клик продлевает серию.
        gesture._on_press()
        gesture._on_release()
        assert first_timer.cancelled
        assert gesture._click_count == 2

        FakeTimer.instances[-1].fire()
        assert controller.calls == ["play_pause"]
    finally:
        gesture.close()


def test_two_clicks_apart_form_separate_series(monkeypatch) -> None:
    """Второй клик через ~0.9 с (> 0.7): сначала одиночный, затем ещё одиночный."""
    FakeTimer.instances = []
    monkeypatch.setattr(gpio_io.threading, "Timer", FakeTimer)
    controller = FakeController()
    controller.source = "radio"
    gesture = _gesture(controller, GPIOConfig(), beep_factory=lambda: None)
    try:
        gesture._on_press()
        gesture._on_release()
        assert FakeTimer.instances[-1].interval == 0.7
        FakeTimer.instances[-1].fire()  # окно истекло: жест «1 клик»
        assert controller.calls == ["next", "speak_current"]

        gesture._on_press()
        gesture._on_release()
        FakeTimer.instances[-1].fire()
        assert controller.calls == [
            "next", "speak_current", "next", "speak_current",
        ]
    finally:
        gesture.close()


# --- писк нажатия ---------------------------------------------------------

@pytest.mark.parametrize("volume, expected", [(40, 80), (90, 100)])
def test_press_plays_beep_once_with_boost(volume, expected) -> None:
    """Нажатие: один писк сразу, громкость +40 с клампом."""
    controller = FakeController()
    controller.volume = volume
    fake_beep = FakeTone()
    gesture = _gesture(controller, beep_factory=lambda: fake_beep)
    try:
        gesture._on_press()
        assert _wait_until(lambda: fake_beep.started == [expected])
        # Отпускание второго писка не добавляет.
        gesture._on_release()
        assert fake_beep.started == [expected]
    finally:
        gesture.close()
    assert "beep" not in controller.calls


def test_two_short_presses_beep_twice() -> None:
    """Два коротких нажатия подряд: два вызова start (писк не «залипает»)."""
    controller = FakeController()
    controller.volume = 40
    fake_beep = FakeTone()
    gesture = _gesture(controller, beep_factory=lambda: fake_beep)
    try:
        gesture._on_press()
        gesture._on_release()
        assert _wait_until(lambda: fake_beep.started == [80])

        gesture._on_press()
        gesture._on_release()
        assert _wait_until(lambda: fake_beep.started == [80, 80])
        assert len(fake_beep.started) == 2
    finally:
        gesture.close()
    assert "beep" not in controller.calls


def _join_hold(gesture) -> None:
    """Дожидается выхода daemon-потока монитора удержания."""
    thread = getattr(gesture, "_hold_thread", None)
    if thread is not None:
        thread.join(timeout=2.0)


def test_hold_beeps_once_on_press() -> None:
    """Удержание: писк на нажатии («кнопка услышана»), вехи и отпускание молчат."""
    controller = FakeController()
    controller.volume = 40
    clock = _Clock(0.0)
    fake_beep = FakeTone()
    gesture = _gesture(
        controller,
        clock=clock,
        beep_factory=lambda: fake_beep,
        sleep=lambda _s: time.sleep(0.001),
    )
    try:
        gesture._on_press()
        assert _wait_until(lambda: fake_beep.started == [80])
        clock.t += 2.0
        gesture._on_held()
        gesture._on_release()
        _join_hold(gesture)
        assert fake_beep.started == [80]
    finally:
        gesture.close()
    assert "beep" not in controller.calls


def test_beep_disabled_by_config() -> None:
    """``gpio.beep_enabled=false`` - писк не создаётся и не играет."""
    controller = FakeController()
    created = []

    def factory():
        created.append(1)
        return FakeTone()

    gesture = _gesture(
        controller, GPIOConfig(beep_enabled=False), beep_factory=factory
    )
    try:
        assert gesture._beep is None
        assert created == []
        gesture._on_press()
        gesture._on_release()
        assert gesture._click_count == 1
    finally:
        gesture.close()
    assert "beep" not in controller.calls


# --- межпроцессный замок: фразы удержания и писк -------------------------

def _wire_audio_lock(controller, lock_path, lock_timeout: float = 0.1):
    """Подключает к фейку тот же фабричный метод, что есть у RadioController."""
    controller.config = SimpleNamespace(
        audio=SimpleNamespace(lock_timeout=lock_timeout)
    )
    seen = []

    def factory(timeout):
        seen.append(timeout)
        return AudioLock(lock_path, timeout=timeout)

    controller._new_audio_lock = factory
    return seen


def test_play_prepared_skipped_when_interprocess_lock_busy(
    tmp_path, caplog
) -> None:
    """Фраза удержания не играет, пока объявление идёт в другом процессе."""
    path = tmp_path / "gpio-audio.lock"
    controller = FakeController()
    _wire_audio_lock(controller, path, lock_timeout=0.05)
    gesture = _gesture(controller, beep_factory=lambda: None)
    held = AudioLock(path)
    assert held.acquire() is True
    try:
        with caplog.at_level(logging.INFO):
            gesture._play_prepared("/tmp/off.mp3")  # не должно бросить
        assert controller.tts.played == []
        assert any(
            "другом процессе" in record.getMessage()
            for record in caplog.records
        )
    finally:
        held.release()
        gesture.close()


def test_play_prepared_plays_after_lock_released(tmp_path) -> None:
    """После освобождения замка фраза удержания снова играет."""
    path = tmp_path / "gpio-audio.lock"
    controller = FakeController()
    _wire_audio_lock(controller, path, lock_timeout=0.05)
    gesture = _gesture(controller, beep_factory=lambda: None)
    held = AudioLock(path)
    assert held.acquire() is True
    try:
        gesture._play_prepared("/tmp/warn.mp3")
        assert controller.tts.played == []
    finally:
        held.release()

    try:
        gesture._play_prepared("/tmp/warn.mp3")
        assert controller.tts.played == [("/tmp/warn.mp3", True)]
    finally:
        gesture.close()


def test_play_prepared_releases_lock_on_exception(tmp_path) -> None:
    """Исключение проигрывания не оставляет межпроцессный замок взятым."""
    path = tmp_path / "gpio-audio.lock"
    controller = FakeController()
    _wire_audio_lock(controller, path, lock_timeout=0.05)

    def boom(path, duck=True):
        raise RuntimeError("play_prepared упал")

    controller.tts.play_prepared = boom
    gesture = _gesture(controller, beep_factory=lambda: None)
    try:
        gesture._play_prepared("/tmp/off.mp3")  # ошибка глотается
    finally:
        gesture.close()

    probe = AudioLock(path)
    assert probe.acquire() is True
    probe.release()


def test_play_prepared_lock_wait_is_capped(tmp_path) -> None:
    """Для реакции на кнопку ждём не больше 2 с, даже если lock_timeout=30."""
    path = tmp_path / "gpio-audio.lock"
    controller = FakeController()
    seen = _wire_audio_lock(controller, path, lock_timeout=30.0)
    gesture = _gesture(controller, beep_factory=lambda: None)
    try:
        gesture._play_prepared("/tmp/off.mp3")
    finally:
        gesture.close()

    assert seen == [2.0]
    assert controller.tts.played == [("/tmp/off.mp3", True)]


def test_play_beep_skipped_when_interprocess_lock_busy(tmp_path) -> None:
    """Писк не вклинивается в объявление из другого процесса (timeout=0)."""
    path = tmp_path / "gpio-audio.lock"
    controller = FakeController()
    controller.volume = 40
    seen = _wire_audio_lock(controller, path, lock_timeout=30.0)
    fake_beep = FakeTone()
    gesture = _gesture(controller, beep_factory=lambda: fake_beep)
    held = AudioLock(path)
    assert held.acquire() is True
    try:
        gesture._play_beep()
        assert fake_beep.started == []
        assert seen == [0.0]
    finally:
        held.release()

    try:
        gesture._play_beep()
        assert fake_beep.started == [80]  # 40 + BEEP_BOOST
    finally:
        gesture.close()


def test_config_beep_enabled_default_yaml_and_env(tmp_path, monkeypatch) -> None:
    from radio.config import load_config

    assert _build_config({}, PROJECT_ROOT).gpio.beep_enabled is True
    cfg = _build_config({"gpio": {"beep_enabled": False}}, PROJECT_ROOT)
    assert cfg.gpio.beep_enabled is False

    monkeypatch.setenv("RADIO_GPIO_BEEP", "0")
    assert load_config(tmp_path / "нет.yaml").gpio.beep_enabled is False


def test_config_hold_milestones_defaults_yaml_and_env(tmp_path, monkeypatch) -> None:
    """Новые вехи удержания: дефолты 5/20/5, YAML и env."""
    from radio.config import load_config

    cfg = _build_config({}, PROJECT_ROOT)
    assert cfg.gpio.source_hold_seconds == 2.0
    assert cfg.gpio.poweroff_warn_seconds == 20.0
    assert cfg.gpio.volume_click_step == 5

    cfg = _build_config(
        {
            "gpio": {
                "source_hold_seconds": 4,
                "poweroff_warn_seconds": 15,
                "volume_click_step": 2,
            }
        },
        PROJECT_ROOT,
    )
    assert cfg.gpio.source_hold_seconds == 4.0
    assert cfg.gpio.poweroff_warn_seconds == 15.0
    assert cfg.gpio.volume_click_step == 2

    monkeypatch.setenv("RADIO_GPIO_SOURCE_HOLD", "6")
    monkeypatch.setenv("RADIO_GPIO_POWEROFF_WARN", "25")
    monkeypatch.setenv("RADIO_GPIO_VOLUME_STEP", "7")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.gpio.source_hold_seconds == 6.0
    assert cfg.gpio.poweroff_warn_seconds == 25.0
    assert cfg.gpio.volume_click_step == 7


# --- удержание: вехи 5/20/30 с -------------------------------------------

def _hold_gesture(controller, clock, cap):
    """Жест с ускоренными часами: монитор доходит ровно до ``cap`` секунд."""
    def fake_sleep(_seconds: float) -> None:
        time.sleep(0.0005)
        clock.t = min(clock.t + 0.1, float(cap))

    return _gesture(controller, clock=clock, sleep=fake_sleep)


def test_hold_before_source_milestone_does_nothing() -> None:
    """Отпускание раньше 2 с: ни смены источника, ни озвучки; писк с нажатия."""
    controller = FakeController()
    clock = _Clock(0.0)
    fake_beep = FakeTone()
    gesture = _gesture(
        controller,
        clock=clock,
        beep_factory=lambda: fake_beep,
        sleep=lambda _s: time.sleep(0.001),
    )
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        clock.t = 1.5
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert controller.calls == []
    assert len(fake_beep.started) == 1  # ровно один - с нажатия


def test_hold_source_milestone_at_two_seconds_speaks_then_switches_source() -> None:
    """2 с от нажатия: сначала озвучка целевого источника, затем переключение."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 2.0)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(lambda: "toggle_source" in controller.calls)
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert controller.calls[:2] == [("speak", "Мой плейлист"), "toggle_source"]
    assert "poweroff" not in controller.calls


def test_hold_source_logs_speak_duration(caplog) -> None:
    """В INFO-логе вехи есть измеренная длительность озвучки."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 2.0)
    try:
        with caplog.at_level(logging.INFO):
            gesture._on_press()
            clock.t = 0.7
            gesture._on_held()
            assert _wait_until(lambda: "toggle_source" in controller.calls)
            gesture._on_release()
            _join_hold(gesture)
    finally:
        gesture.close()
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "сказали 'Мой плейлист'" in text
    assert re.search(r"за \d+\.\d{2} с, переключили источник", text)


def test_hold_source_speak_failure_still_switches() -> None:
    """Ошибка озвучки не мешает переключить источник."""
    controller = FakeController()
    controller.speak_error = True
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 2.0)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(lambda: "toggle_source" in controller.calls)
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert controller.calls[0] == "toggle_source"


def test_hold_twenty_seconds_plays_prepared_warning() -> None:
    """20 с от нажатия: играет заранее подготовленный файл предупреждения."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 20.0)
    gesture._poweroff_warn_path = "/tmp/warn.mp3"
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(
            lambda: ("/tmp/warn.mp3", True) in controller.tts.played
        )
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert "poweroff" not in controller.calls


def test_hold_thirty_seconds_plays_phrase_and_powers_off() -> None:
    """30 с от нажатия: «Выключение», пауза на фразу и poweroff."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 30.0)
    gesture._poweroff_warn_path = "/tmp/warn.mp3"
    gesture._poweroff_path = "/tmp/off.mp3"
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(lambda: "poweroff" in controller.calls)
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert ("/tmp/off.mp3", True) in controller.tts.played
    assert "poweroff" in controller.calls


def test_prepare_hold_phrases_caches_poweroff_and_sources(monkeypatch) -> None:
    """Готовятся фразы выключения, плейлиста и «Радио <имя>» для всех станций."""
    monkeypatch.setattr(
        station_catalog,
        "STATIONS",
        [SimpleNamespace(name="Станция А"), SimpleNamespace(name="Станция Б")],
    )
    controller = FakeController()
    gesture = _gesture(controller)
    try:
        gesture.prepare_hold_phrases()
    finally:
        gesture.close()
    assert controller.tts.prepared == [
        "Выключение через 10 секунд",
        "Выключение",
        "Мой плейлист",
        "Плейлист",
        "Радио Станция А",
        "Радио Станция Б",
    ]
    assert gesture._poweroff_warn_path == "/tmp/1.mp3"
    assert gesture._poweroff_path == "/tmp/2.mp3"


def test_prepare_hold_phrases_continues_after_error(monkeypatch) -> None:
    """Ошибка одной фразы не мешает подготовить остальные."""
    monkeypatch.setattr(
        station_catalog,
        "STATIONS",
        [SimpleNamespace(name="Плохая"), SimpleNamespace(name="Хорошая")],
    )
    controller = FakeController()
    calls = []

    def prepare(text):
        if text == "Радио Плохая":
            raise RuntimeError("gTTS недоступен")
        calls.append(text)
        return "/tmp/phrase.mp3"

    controller.tts.prepare = prepare
    gesture = _gesture(controller)
    try:
        gesture.prepare_hold_phrases()
    finally:
        gesture.close()

    assert "Мой плейлист" in calls
    assert "Плейлист" in calls
    assert "Радио Хорошая" in calls
    assert "Радио Плохая" not in calls
    assert "Выключение" in calls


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


def test_on_press_flashes_once_without_beep() -> None:
    """Нажатие: вспышка; писк в этом тесте выключен."""
    controller = FakeController()
    fake_led = FakeLED()
    gesture = GestureController(
        controller,
        GPIOConfig(),
        button_factory=lambda: FakeButton(),
        led_factory=lambda: fake_led,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
        beep_factory=lambda: None,
    )
    try:
        gesture._on_press()
    finally:
        gesture.close()
    assert fake_led.on_calls == 1 and fake_led.off_calls == 1
    assert "beep" not in controller.calls


@pytest.mark.parametrize("clicks", [1, 2, 3, 4])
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
    assert fake_led.on_calls == min(clicks, 3)
    assert fake_led.off_calls == min(clicks, 3)


# --- отображение состояния для LED ---------------------------------------

def test_state_provider_mapping() -> None:
    controller = FakeController()
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True, status_poll=0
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
        controller, GPIOConfig(), net_check=lambda: False, status_poll=0
    )
    assert provider() == led_mod.STATE_NO_NET


def test_state_provider_announcing_overrides_no_net() -> None:
    controller = FakeController()
    controller._announcing = True
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: False, status_poll=0
    )
    assert provider() == led_mod.STATE_ANNOUNCEMENT


def test_state_provider_exception_is_paused() -> None:
    controller = FakeController()
    controller.mpd = RaisingMPD()  # type: ignore[assignment]
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True, status_poll=0
    )
    assert provider() == led_mod.STATE_PAUSED


def test_state_provider_explicit_announcing_callable() -> None:
    controller = FakeController()
    controller.mpd = FakeMPD("play")
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True, announcing=lambda: True, status_poll=0
    )
    assert provider() == led_mod.STATE_ANNOUNCEMENT


def test_state_provider_without_announcing_signal() -> None:
    """Контроллер без ``is_announcing`` - просто нет объявления, без падения."""
    class Bare:
        def __init__(self) -> None:
            self.source = "radio"
            self.mpd = FakeMPD("play")

        def player_status(self):
            return self.mpd.status()

    provider = gpio_io.make_state_provider(Bare(), GPIOConfig(), net_check=lambda: True, status_poll=0)
    assert provider() == led_mod.STATE_RADIO


def test_default_has_network_returns_bool() -> None:
    assert isinstance(gpio_io.default_has_network(timeout=0.1), bool)


# --- кэш статуса плеера в провайдере LED ---------------------------------

class _CountingStatus:
    """Порт состояния, считающий обращения к плееру."""

    def __init__(self, state: str = "play") -> None:
        self.state = state
        self.calls = 0
        self.source = "radio"

    def player_status(self):
        self.calls += 1
        return {"state": self.state}

    def is_announcing(self) -> bool:
        return False


def test_state_provider_caches_player_status() -> None:
    """Тик LED 50 мс, но плеер спрашиваем раз в ``status_poll`` (0.5 с)."""
    now = {"t": 0.0}
    controller = _CountingStatus()
    provider = gpio_io.make_state_provider(
        controller,
        GPIOConfig(),
        net_check=lambda: True,
        clock=lambda: now["t"],
        status_poll=0.5,
    )

    for _ in range(10):  # 10 тиков по 50 мс = 0.5 с
        provider()
        now["t"] += 0.05
    assert controller.calls == 1

    now["t"] += 0.6
    provider()
    assert controller.calls == 2

    # Внутри окна состояние обновляется из кэша - без запроса.
    controller.state = "pause"
    assert provider() == led_mod.STATE_RADIO
    assert controller.calls == 2

    now["t"] += 0.6
    assert provider() == led_mod.STATE_PAUSED
    assert controller.calls == 3


def test_state_provider_status_poll_zero_disables_cache() -> None:
    """``status_poll=0`` - каждый вызов идёт в плеер (режим тестов)."""
    controller = _CountingStatus()
    provider = gpio_io.make_state_provider(
        controller, GPIOConfig(), net_check=lambda: True, status_poll=0
    )
    provider()
    provider()
    assert controller.calls == 2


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
    assert fake_button.when_pressed is None  # edge-колбэки больше не нужны
    assert fake_button.reads > 0  # кнопку ведёт опрос пина (watchdog)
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

def test_short_hold_without_milestone_counts_as_click() -> None:
    """Нажатие 0.7-2 с: when_held сработал, но вехи не было - это клик."""
    controller = FakeController()
    gesture = _gesture(controller, GPIOConfig(click_window=0.05))
    try:
        gesture._on_press()
        gesture._on_held()  # gpiozero: hold_time 0.7 с истёк
        time.sleep(0.05)
        gesture._on_release()  # отпустили до вехи 2 с
        assert _wait_until(lambda: controller.calls == ["next", "speak_current"])
    finally:
        gesture.close()


def test_hold_with_milestone_does_not_count_as_click() -> None:
    """Если удержание дошло до вехи - отпускание клик не добавляет."""
    controller = FakeController()
    gesture = _gesture(controller, GPIOConfig(click_window=0.05))
    try:
        gesture._on_press()
        gesture._on_held()
        gesture._hold_action_done = True  # веха смены источника отработала
        gesture._on_release()
        time.sleep(0.25)
        assert controller.calls == []
        assert gesture._click_count == 0
    finally:
        gesture.close()


def _pin_hold_gesture(controller, clock, cap, button, click_window=10.0):
    """Жест с явной кнопкой: монитор читает её ``is_pressed`` как страховку."""
    def fake_sleep(_seconds: float) -> None:
        time.sleep(0.001)
        clock.t = min(clock.t + 0.1, float(cap))

    return _gesture(
        controller,
        GPIOConfig(click_window=click_window),
        clock=clock,
        button_factory=lambda: button,
        sleep=fake_sleep,
    )


def test_hold_monitor_finishes_press_by_pin_when_release_is_lost() -> None:
    """``when_released`` потерян: пин отпущен - монитор завершает нажатие кликом."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=True)
    gesture = _pin_hold_gesture(controller, clock, 2.0, button)
    try:
        gesture._on_press()
        clock.t = 0.8
        gesture._on_held()
        button.is_pressed = False  # событие отпускания так и не придёт

        assert _wait_until(lambda: gesture._click_count == 1)
        _join_hold(gesture)

        assert gesture._click_count == 1
        assert gesture._released_seq == gesture._press_seq
    finally:
        gesture.close()
    assert "toggle_source" not in controller.calls
    assert "poweroff" not in controller.calls


def test_hold_monitor_with_pin_still_pressed_powers_off() -> None:
    """Пин читается нажатым всё удержание - poweroff на 30 с как раньше."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=True)
    gesture = _pin_hold_gesture(controller, clock, 30.0, button)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()

        assert _wait_until(lambda: "poweroff" in controller.calls)
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert "poweroff" in controller.calls
    assert gesture._click_count == 0


def test_hold_monitor_single_unpressed_poll_is_debounce() -> None:
    """Одиночное ``is_pressed=False`` (дребезг) не завершает нажатие."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=True)
    sleeps = {"n": 0}

    def fake_sleep(_seconds: float) -> None:
        time.sleep(0.001)
        clock.t = min(clock.t + 0.1, 2.0)
        sleeps["n"] += 1
        # Первый опрос после сна увидит False, следующий - снова True.
        button.is_pressed = sleeps["n"] != 1

    gesture = _gesture(
        controller,
        GPIOConfig(click_window=10.0),
        clock=clock,
        button_factory=lambda: button,
        sleep=fake_sleep,
    )
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()

        assert _wait_until(lambda: "toggle_source" in controller.calls)
        assert gesture._released_seq is None  # нажатие не завершено дребезгом

        clock.t = 2.0
        gesture._on_release()
        _join_hold(gesture)
    finally:
        gesture.close()
    assert gesture._click_count == 0


def test_pin_finish_then_when_released_counts_one_click() -> None:
    """Монитор и ``when_released`` оба завершили нажатие - клик ровно один."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=True)
    gesture = _pin_hold_gesture(controller, clock, 2.0, button)
    try:
        gesture._on_press()
        clock.t = 0.8
        gesture._on_held()
        button.is_pressed = False

        assert _wait_until(lambda: gesture._click_count == 1)
        gesture._on_release()  # запоздавшее when_released
        _join_hold(gesture)

        assert gesture._click_count == 1
    finally:
        gesture.close()


def test_pin_finish_then_release_after_hold_does_not_click() -> None:
    """Удержание с вехой: завершение монитором и отпускание не дают клика."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=True)
    gesture = _pin_hold_gesture(controller, clock, 2.0, button)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(lambda: "toggle_source" in controller.calls)

        button.is_pressed = False
        assert _wait_until(
            lambda: gesture._released_seq == gesture._press_seq
        )
        gesture._on_release()  # когда-нибудь придёт и оно
        _join_hold(gesture)

        assert gesture._click_count == 0
    finally:
        gesture.close()
    assert "toggle_source" in controller.calls


def test_long_release_without_milestone_does_not_click() -> None:
    """Долгое нажатие без вехи не превращается в клик (иначе смена станции)."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _gesture(controller, clock=clock)
    try:
        gesture._on_press()
        clock.t = 5.0
        gesture._held = True
        gesture._hold_action_done = False
        gesture._on_release()
        time.sleep(0.1)
        assert gesture._click_count == 0
    finally:
        gesture.close()
    assert controller.calls == []


def test_late_when_held_after_release_is_ignored() -> None:
    """Запоздавший ``_on_held`` после тапа не запускает монитор (регресс)."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 31.0)
    try:
        gesture._on_press()
        clock.t = 0.8
        gesture._on_release()  # обычный тап: клик
        assert gesture._click_count == 1

        gesture._on_held()  # gpiozero HoldThread опоздал уже после отпускания
        assert gesture._hold_thread is None

        clock.t = 31.0
        time.sleep(0.05)
        assert "toggle_source" not in controller.calls
        assert "poweroff" not in controller.calls
        assert gesture._click_count == 1
    finally:
        gesture.close()


def test_release_without_when_held_does_not_click() -> None:
    """Долгое нажатие без ``when_held`` не кликает (held=False)."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _gesture(controller, clock=clock)
    try:
        gesture._on_press()
        clock.t = 10.0
        gesture._on_release()
        time.sleep(0.1)
        assert gesture._click_count == 0
        assert controller.calls == []
    finally:
        gesture.close()


def test_poweroff_at_thirty_seconds_and_no_click_after() -> None:
    """Poweroff ровно на 30 с от нажатия; отпускание после него не даёт клика."""
    controller = FakeController()
    clock = _Clock(0.0)
    gesture = _hold_gesture(controller, clock, 30.0)
    gesture._poweroff_path = "/tmp/off.mp3"
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert _wait_until(lambda: "poweroff" in controller.calls)
        gesture._on_release()
        time.sleep(0.1)
        assert gesture._click_count == 0
    finally:
        gesture.close()
    assert "poweroff" in controller.calls


def test_second_press_during_long_speak_stops_old_monitor() -> None:
    """Старый монитор, застрявший в ``speak()``, не трогает новое нажатие."""
    controller = FakeController()
    clock = _Clock(0.0)
    speak_entered = threading.Event()
    speak_release = threading.Event()

    def blocking_speak(text) -> None:
        controller.calls.append(("speak", text))
        speak_entered.set()
        speak_release.wait(timeout=5.0)

    controller.speak = blocking_speak
    gesture = _hold_gesture(controller, clock, 2.0)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert speak_entered.wait(timeout=2.0)

        # Отпускаем и нажимаем снова, пока старый монитор ещё в speak().
        clock.t = 2.0
        gesture._on_release()
        gesture._on_press()
        clock.t = 21.0
        speak_release.set()
        _join_hold(gesture)
        time.sleep(0.05)

        assert "toggle_source" not in controller.calls
        assert "poweroff" not in controller.calls
    finally:
        speak_release.set()
        gesture.close()


def test_on_press_submits_single_feedback_job_for_flash_and_beep(monkeypatch) -> None:
    """Одна задача в очереди отклика: вспышка и писк оба случаются."""
    controller = FakeController()
    controller.volume = 40
    fake_led = FakeLED()
    fake_beep = FakeTone()
    gesture = GestureController(
        controller,
        GPIOConfig(),
        button_factory=lambda: FakeButton(),
        led_factory=lambda: fake_led,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
        beep_factory=lambda: fake_beep,
    )
    jobs = []
    monkeypatch.setattr(gesture, "_submit_feedback", jobs.append)
    try:
        gesture._on_press()
        assert len(jobs) == 1
        jobs[0]()
    finally:
        gesture.close()
    assert fake_led.on_calls == 1 and fake_led.off_calls == 1
    assert fake_beep.started == [80]

# --- опрос пина: свой watchdog вместо edge-колбэков --------------------


def _watch_gesture(controller, button, config: Optional[GPIOConfig] = None):
    """Жест с реальным потоком опроса пина (маленькие пороги дребезга)."""
    return GestureController(
        controller,
        config or GPIOConfig(
            click_window=0.05, hold_time=0.15, source_hold_seconds=0.5
        ),
        button_factory=lambda: button,
        beep_factory=lambda: None,
        poll_seconds=0.005,
        press_debounce=0.02,
        release_debounce=0.04,
    )


def test_watch_pin_click_is_counted() -> None:
    """Опрос пина: обычный клик доходит до жеста (edge-колбэки не нужны)."""
    controller = FakeController()
    button = FakeButton(pressed=False)
    gesture = _watch_gesture(controller, button)
    try:
        gesture.start_watching()
        assert _wait_until(lambda: button.reads > 0)

        button.is_pressed = True
        time.sleep(0.06)
        button.is_pressed = False

        assert _wait_until(lambda: "next" in controller.calls)
        assert gesture._click_count == 0  # жест уже разобран
    finally:
        gesture.close()


def test_watch_pin_spike_shorter_than_press_debounce_is_ignored() -> None:
    """Дребезг короче press_debounce не считается нажатием."""
    controller = FakeController()
    button = FakeButton(pressed=False)
    gesture = _watch_gesture(controller, button)
    try:
        gesture.start_watching()
        assert _wait_until(lambda: button.reads > 0)

        button.is_pressed = True
        time.sleep(0.006)  # меньше press_debounce (20 мс)
        button.is_pressed = False
        time.sleep(0.08)

        assert gesture._click_count == 0
        assert controller.calls == []
    finally:
        gesture.close()


def test_watch_pin_release_glitch_does_not_split_hold() -> None:
    """Провал линии короче release_debounce не рвёт удержание на клики."""
    controller = FakeController()
    button = FakeButton(pressed=False)
    gesture = _watch_gesture(
        controller,
        button,
        GPIOConfig(click_window=0.05, hold_time=0.08, source_hold_seconds=0.25),
    )
    try:
        gesture.start_watching()
        assert _wait_until(lambda: button.reads > 0)

        button.is_pressed = True
        time.sleep(0.10)  # когда-то здесь when_held уже сработал бы
        button.is_pressed = False
        time.sleep(0.015)  # короче release_debounce (40 мс)
        button.is_pressed = True

        assert _wait_until(lambda: "toggle_source" in controller.calls, 1.0)
        time.sleep(0.12)
        button.is_pressed = False
        time.sleep(0.1)

        assert "next" not in controller.calls  # нажатие не превратилось в клик
        assert gesture._click_count == 0
    finally:
        gesture.close()


def test_watch_pin_starts_once() -> None:
    """Повторный start_watching не создаёт второй поток опроса."""
    controller = FakeController()
    button = FakeButton(pressed=False)
    gesture = _watch_gesture(controller, button)
    try:
        gesture.start_watching()
        first = gesture._watcher_thread
        gesture.start_watching()
        assert gesture._watcher_thread is first
    finally:
        gesture.close()
    assert gesture._watcher_thread is None

def test_start_watching_detaches_edge_detection() -> None:
    """edge-детект gpiozero снимается: остаётся только чтение пина."""

    class Pin:
        def __init__(self) -> None:
            self.when_changed = object()

    class WiredButton(FakeButton):
        def __init__(self) -> None:
            super().__init__(pressed=False)
            self.pin = Pin()

    button = WiredButton()
    gesture = _watch_gesture(FakeController(), button)
    try:
        gesture.start_watching()
        assert button.pin.when_changed is None
    finally:
        gesture.close()

def test_release_during_long_speak_still_switches_source() -> None:
    """Отпускание во время озвучки не отменяет смену: веха 2 с уже была."""
    controller = FakeController()
    clock = _Clock(0.0)
    speak_entered = threading.Event()
    speak_release = threading.Event()

    def blocking_speak(text) -> None:
        controller.calls.append(("speak", text))
        speak_entered.set()
        speak_release.wait(timeout=5.0)

    controller.speak = blocking_speak
    gesture = _hold_gesture(controller, clock, 2.0)
    try:
        gesture._on_press()
        clock.t = 0.7
        gesture._on_held()
        assert speak_entered.wait(timeout=2.0)

        clock.t = 3.0
        gesture._on_release()  # отпустил, пока фраза ещё играет
        speak_release.set()
        _join_hold(gesture)
        time.sleep(0.05)

        assert "toggle_source" in controller.calls
        assert gesture._click_count == 0
    finally:
        speak_release.set()
        gesture.close()

def test_watch_pin_read_error_is_not_a_press() -> None:
    """Сбой чтения пина не считается нажатием (иначе poweroff по ошибке)."""

    class BrokenButton(FakeButton):
        @property
        def is_pressed(self) -> bool:
            raise RuntimeError("gpio read failed")

        @is_pressed.setter
        def is_pressed(self, value: bool) -> None:
            pass

    controller = FakeController()
    gesture = _watch_gesture(controller, BrokenButton(pressed=False))
    try:
        gesture.start_watching()
        time.sleep(0.06)
        assert gesture._held is False
        assert gesture._click_count == 0
        assert controller.calls == []
    finally:
        gesture.close()

def test_watch_pin_start_pressed_counts_click_not_phantom_hold() -> None:
    """Кнопка нажата ДО старта сервиса: это клик, а не «удержание N с»."""
    controller = FakeController()
    button = FakeButton(pressed=True)
    gesture = _watch_gesture(controller, button)
    try:
        gesture.start_watching()
        assert _wait_until(lambda: gesture._press_seq == 1)
        time.sleep(0.03)  # короче hold_time (0.15 с)
        button.is_pressed = False

        assert _wait_until(lambda: "next" in controller.calls)
        assert gesture._released_seq == gesture._press_seq == 1
        assert gesture._hold_thread is None  # монитор удержания не запускался
        assert "poweroff" not in controller.calls
    finally:
        gesture.close()


def _timed_watch_gesture(controller, button, clock):
    """Жест с ускоренными часами: вехи 2/20/30 с без реального ожидания."""
    def fake_sleep(_seconds: float) -> None:
        time.sleep(0.002)
        clock.t += 0.05

    return GestureController(
        controller,
        GPIOConfig(
            click_window=0.05,
            hold_time=0.7,
            source_hold_seconds=2.0,
            poweroff_warn_seconds=20.0,
            poweroff_hold=30.0,
        ),
        button_factory=lambda: button,
        beep_factory=lambda: None,
        clock=clock,
        sleep=fake_sleep,
        poll_seconds=0.005,
        press_debounce=0.02,
        release_debounce=0.04,
    )


def test_watch_pin_hold_twenty_seconds_plays_warning() -> None:
    """Веха 20 с через поток опроса: предупреждение, но БЕЗ poweroff."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=False)
    gesture = _timed_watch_gesture(controller, button, clock)
    gesture._poweroff_warn_path = "/tmp/warn.mp3"
    try:
        button.is_pressed = True
        gesture.start_watching()

        assert _wait_until(
            lambda: ("/tmp/warn.mp3", True) in controller.tts.played, 10.0
        )
        assert "toggle_source" in controller.calls  # веха 2 с тоже прошла
        assert "poweroff" not in controller.calls

        button.is_pressed = False
        assert _wait_until(lambda: gesture._held is False, 2.0)
        assert "poweroff" not in controller.calls
    finally:
        gesture.close()


def test_watch_pin_hold_thirty_seconds_powers_off_once() -> None:
    """Веха 30 с через поток опроса: выключение ровно один раз, без клика."""
    controller = FakeController()
    clock = _Clock(0.0)
    button = FakeButton(pressed=False)
    gesture = _timed_watch_gesture(controller, button, clock)
    gesture._poweroff_path = "/tmp/off.mp3"
    try:
        button.is_pressed = True
        gesture.start_watching()

        assert _wait_until(lambda: "poweroff" in controller.calls, 15.0)
        assert controller.calls.count("poweroff") == 1
        assert gesture._click_count == 0
    finally:
        gesture.close()
