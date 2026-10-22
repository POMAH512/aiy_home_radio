"""Кнопка и светодиод на GPIO (gpiozero) с распознаванием жестов.

Железо: ``Button(pin)`` + ``LED(pin)``. Нажатие/отпускание определяет не
edge-событие gpiozero, а собственный поток опроса пина (``_watch_pin``):
на Pi 3 с RPi.GPIO 0.7.1 события теряются, а чтение ``is_pressed`` — нет.

Жесты:

- 1 короткое нажатие — следующий трек/станция (``next``); на радио сразу
  проговариваем название станции;
- 2 — пауза/играть (``play_pause``);
- 3 — громкость +5 и озвучка «Громкость N» (ВВЕРХ);
- 4 — громкость −5 и озвучка «Громкость N» (ВНИЗ);
- удержание 2 с — смена источника и озвучка источника;
- удержание 20 с — предупреждение «Выключение через 10 секунд»;
- удержание 30 с — «Выключение», пауза на фразу и выключение питания.

На нажатие — короткая вспышка и писк. Обратную связь НЕ выполняем прямо в
потоке опроса: блокирующий звук/вспышка сдвинули бы определение отпускания
(и, значит, границы клика). Обратная связь уходит в отдельный демон-поток
(см. :meth:`GestureController._submit_feedback`).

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
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from . import led, logsetup
from . import stations as station_catalog
from .audio.beep import BeepService
from .audio.lock import AudioLock
from .config import GPIOConfig
from .workers import Workers

if TYPE_CHECKING:  # pragma: no cover - только для типов, без рантайм-зависимости
    from .gpio_ports import ButtonActions, StatusSource

log = logging.getLogger(__name__)

#: Адрес для проверки маршрута: UDP-``connect`` пакетов не отправляет.
_NET_PROBE_ADDR = ("8.8.8.8", 53)
#: Как часто перепроверять сеть в провайдере состояния LED (сек).
_NET_POLL_SECONDS = 5.0
#: Как часто реально спрашивать плеер для LED (сек); тик индикатора — 50 мс.
_STATUS_POLL_SECONDS = 0.5
#: Шаг опроса времени в мониторе удержания (сек).
_HOLD_POLL_SECONDS = 0.1
#: Шаг опроса пина кнопки (сек). Edge-события RPi.GPIO 0.7.1 на этом Pi
#: теряются (нажатие 5.98 с не дошло до сервиса вовсе, а отпускание 0.26 с
#: пришло как удержание), поэтому кнопку ведёт собственный поток опроса.
_PIN_POLL_SECONDS = 0.01
#: Сколько пин должен стабильно читаться «нажато», чтобы засчитать нажатие:
#: дребезг контакта — единицы миллисекунд.
_PRESS_DEBOUNCE_SECONDS = 0.03
#: То же для отпускания. 60 мс: дребезг контакта ~1-5 мс, а пауза между
#: быстрыми кликами пользователя (замер 22.10.2026) — 120-190 мс, её нельзя
#: «съедать» более длинным фильтром, иначе 3/4 клика сольются в один.
_RELEASE_DEBOUNCE_SECONDS = 0.06
#: Запас сверх ``poweroff_hold``: если отпускание потерялось, монитор
#: останавливается сам, но устройство НЕ выключает.
_HOLD_OVERRUN_SECONDS = 5.0
#: Сколько подряд опросов пина (по ``_HOLD_POLL_SECONDS``) должны показать
#: «отпущено», чтобы монитор завершил нажатие сам. Это ТОЛЬКО страховка на
#: случай смерти потока опроса: штатно отпускание приходит из ``_watch_pin``
#: через 60 мс, поэтому 1.0 с здесь никогда не срабатывает раньше него.
_MONITOR_RELEASE_POLLS = 10
#: Пауза после фразы «Выключение», чтобы она успела прозвучать (сек).
_POWEROFF_PHRASE_DELAY = 1.2
#: Пауза между вызовами gTTS при прогреве фраз (сек).
_PHRASE_PREPARE_PAUSE = 0.2
#: Заранее подготовленные фразы удержания.
POWEROFF_WARN_TEXT = "Выключение через 10 секунд"
POWEROFF_TEXT = "Выключение"
#: Окно отклика LED после жеста (сек): индикатор в это время не трогает LED.
_FEEDBACK_SECONDS = 0.25
#: Длительность одной вспышки/паузы обратной связи (сек).
_FLASH_INTERVAL = 0.05
#: Сигнал остановки фонового потока обратной связи.
_FEEDBACK_STOP = object()
#: Насколько писк короткого нажатия громче текущей громкости плеера.
BEEP_BOOST = 40
#: Предел ожидания межпроцессного замка для фразы удержания, сек. Это реакция
#: на кнопку: ждать полный ``audio.lock_timeout`` (по умолчанию 5 с) нельзя.
_PREPARED_LOCK_MAX_WAIT = 2.0

#: Количество коротких нажатий -> имя действия.
GESTURES = {
    1: "next",
    2: "play_pause",
    3: "volume_up",
    4: "volume_down",
}


class GestureController:
    """Преобразует события кнопки в вызовы :class:`~radio.control.Controller`."""

    def __init__(
        self,
        controller: "ButtonActions",
        config: Optional[GPIOConfig] = None,
        button_factory: Optional[Callable[[], object]] = None,
        led_factory: Optional[Callable[[], object]] = None,
        clock: Callable[[], float] = time.monotonic,
        volume_step: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        beep_factory: Optional[Callable[[], object]] = None,
        stations_file: Optional[Path] = None,
        poll_seconds: float = _PIN_POLL_SECONDS,
        press_debounce: float = _PRESS_DEBOUNCE_SECONDS,
        release_debounce: float = _RELEASE_DEBOUNCE_SECONDS,
    ) -> None:
        self.actions = controller
        #: Прежнее имя: часть вызовов/тестов обращается к ``gesture.controller``.
        self.controller = controller
        self._stations_file = stations_file
        self.config = config or GPIOConfig()
        self.volume_step = int(
            getattr(self.config, "volume_click_step", volume_step)
        )
        self._clock = clock
        self._sleep = sleep
        self._button = button_factory() if button_factory else self._default_button()
        self._led = led_factory() if led_factory else None

        #: Легаси-писк короткого нажатия (``gpio.beep_enabled``); None — выключен.
        self._beep = None
        if getattr(self.config, "beep_enabled", True):
            try:
                self._beep = (
                    beep_factory() if beep_factory else self._default_beep()
                )
            except Exception as exc:  # noqa: BLE001 - звук не должен ронять сервис
                log.debug("GPIO: писк недоступен: %s", exc)

        #: Пути заранее подготовленных фраз удержания (заполняет фон).
        self._poweroff_warn_path: Optional[object] = None
        self._poweroff_path: Optional[object] = None

        self._lock = threading.Lock()
        self._click_count = 0
        self._click_timer: Optional[threading.Timer] = None
        self._pressed_at = 0.0
        self._held = False
        #: Поколение нажатия: ``when_held`` приходит из отдельного ``HoldThread``
        #: и может опоздать уже после отпускания. Монитор вех сверяет номер
        #: поколения, чтобы запоздавшее событие/старый монитор не трогали новое
        #: нажатие и не выключали устройство.
        self._press_seq = 0
        self._released_seq: Optional[int] = None
        #: Дошло ли удержание до первой вехи (смена источника). Нужно, чтобы
        #: отпускание решало «клик или удержание» по факту действия, а не по
        #: факту срабатывания ``when_held``: gpiozero считает удержанием всё,
        #: что дольше ``hold_time`` (0.7 с), а веха у нас — 2 с.
        self._hold_action_done = False
        self._hold_thread: Optional[threading.Thread] = None
        #: До какого момента LED принадлежит слою жестов (индикатор уступает).
        self._feedback_until = 0.0
        #: Фон обратной связи: бип/вспышки идут ВНЕ потока кнопки (вместимость 1).
        self._feedback = queue.Queue(maxsize=1)
        self._feedback_thread: Optional[threading.Thread] = None
        self._feedback_lock = threading.Lock()
        self._closing = False

        #: Опрос пина — источник истины о нажатии/отпускании (см. _watch_pin).
        self._poll_seconds = float(poll_seconds)
        self._press_debounce = float(press_debounce)
        self._release_debounce = float(release_debounce)
        self._watcher_thread: Optional[threading.Thread] = None
        self._watch_lock = threading.Lock()
        self._watch_stopped = threading.Event()
        self._watch_stopped.set()

    # --- «железо» --------------------------------------------------------

    def _default_button(self):
        """Кнопка на реальном GPIO (gpiozero импортируется лениво).

        ``bounce_time`` gpiozero не нужен: дребезг фильтрует ``_watch_pin``
        (свои пороги для нажатия и отпускания). Кнопка остаётся ради чтения
        пина (``is_pressed``) и общего ``close``.
        """
        from gpiozero import Button

        return Button(
            self.config.button_pin,
            hold_time=self.config.hold_time,
            bounce_time=self.config.bounce_time,
        )

    def _default_beep(self):
        """Единый писк с буфером ``audio.sample_latency_ms`` из конфига.

        Берём общий на процесс сервис (его же использует ``controller.beep``):
        один экземпляр на приложение, PCM прогрет при старте.
        """
        return BeepService.shared()

    def _prepared_lock_timeout(self) -> float:
        """Таймаут замка для фразы удержания: ``audio.lock_timeout``, но <= 2 с.

        Конфиг аудио берём у того же объекта, что выполняет ``ButtonActions``
        (в бою это :class:`radio.control.RadioController`): новых ключей не
        заводим. Если контроллер не отдаёт конфиг — 2 с, чтобы кнопка не ждала
        полный 30-секундный таймаут объявления.
        """
        audio = getattr(getattr(self.actions, "config", None), "audio", None)
        configured = getattr(audio, "lock_timeout", None)
        if configured is None:
            return _PREPARED_LOCK_MAX_WAIT
        try:
            return min(max(0.0, float(configured)), _PREPARED_LOCK_MAX_WAIT)
        except (TypeError, ValueError):
            return _PREPARED_LOCK_MAX_WAIT

    def _new_audio_lock(self, timeout: float) -> AudioLock:
        """Межпроцессный замок аудио — тот же, что у ``RadioController``.

        Путь/таймаут не дублируем: просим замок у контроллера (его
        ``_new_audio_lock`` учитывает ``audio.lock_path`` и ``RADIO_AUDIO_LOCK``).
        Фолбэк — обычный :class:`AudioLock` с путём по умолчанию/из окружения
        (нужен фейкам в тестах и нестандартным действиям кнопки).
        """
        factory = getattr(self.actions, "_new_audio_lock", None)
        if callable(factory):
            try:
                return factory(timeout)
            except Exception as exc:  # noqa: BLE001 - звук не должен ронять поток
                log.debug("GPIO: замок через контроллер недоступен: %s", exc)
        return AudioLock(None, timeout=timeout)

    def start_watching(self) -> None:
        """Запускает поток опроса пина (вместо edge-колбэков gpiozero).

        Вызывается из :func:`run` после создания контроллера. В тестах, где
        события подаются прямыми вызовами ``_on_press``/``_on_release``, поток
        не нужен и не стартует.
        """
        with self._watch_lock:
            if self._closing:
                # Перезапуск на уже закрытом контроллере не имеет смысла:
                # поток сразу вышел бы. Говорим явно, а не «молча ничего».
                log.warning("GPIO: опрос пина не запущен — сервис остановлен")
                return
            thread = self._watcher_thread
            if thread is not None and thread.is_alive():
                return
            self._detach_edge_detection()
            self._watch_stopped.clear()
            thread = threading.Thread(
                target=self._watch_pin, name="gpio-pin", daemon=True
            )
            self._watcher_thread = thread
            thread.start()

    def _detach_edge_detection(self) -> None:
        """Снимает edge-детект gpiozero/RPi.GPIO: кнопку ведёт опрос пина.

        Именно этот механизм и терял события на Pi 3 (поток RPi.GPIO с
        ``add_event_detect``). Оставляем только чтение уровня — ему сбой
        edge-потока уже не может помешать.
        """
        pin = getattr(self._button, "pin", None)
        if pin is None:
            return
        try:
            pin.when_changed = None
        except Exception as exc:  # noqa: BLE001 - опрос работает и без этого
            log.debug("GPIO: не удалось снять edge-детект: %s", exc)

    def _watch_pin(self) -> None:
        """Обёртка потока опроса: гарантирует отметку остановки и лог сбоя."""
        try:
            self._watch_loop()
        except Exception:  # noqa: BLE001 - поток не должен умереть молча
            log.exception("GPIO: поток опроса пина остановился")
        finally:
            self._watch_stopped.set()
            log.info("GPIO: опрос пина остановлен")

    def _watch_loop(self) -> None:
        """Ведёт кнопку по чтению пина: нажатие/отпускание/начало удержания.

        Почему не ``when_pressed``/``when_released``: на этом Pi (RPi.GPIO
        0.7.1, ядро 5.10.17-v7+) edge-события теряются — замер 22.10.2026
        показал нажатие 5.98 с, которого сервис не увидел вовсе, и отпускание
        0.26 с, после которого gpiozero всё равно выдал «удержание». Чтение
        ``is_pressed`` при этом всегда корректно, поэтому источник истины —
        опрос.

        Дребезг: нажатие засчитывается после ``press_debounce`` стабильного
        «нажато», отпускание — после ``release_debounce`` стабильного
        «отпущено». Удержание начинает монитор ровно на ``hold_time`` от
        фактического нажатия (как раньше делал ``when_held``).
        """
        initial = self._read_pin()
        # Нажатие, существующее на старте, НЕ считаем уже совершённым: иначе
        # _press_seq/_pressed_at остались бы нулевыми и отпускание дало бы
        # «удержание N с» без вехи (а poweroff считался бы от старта сервиса).
        # Ведём его как кандидата — обычный путь нажатия сработает через
        # press_debounce.
        stable = False
        candidate = bool(initial)
        candidate_since = self._clock()
        #: None — нажатия нет. Именно None, а не 0.0: с инъекцией часов время
        #: может начинаться с нуля, и `if pressed_at` тогда врал бы.
        pressed_at: Optional[float] = None
        hold_fired = False
        #: Монитор удержания стартует не позже первой вехи, иначе нажатие
        #: длиннее hold_time, но короче source_hold_seconds, уйдёт в
        #: «удержание без вехи — без клика» и не сделает ничего.
        hold_after = min(
            self.config.hold_time, self.config.source_hold_seconds
        )
        log.info(
            "GPIO: опрос пина запущен (шаг %.0f мс, дребезг %.0f/%.0f мс)",
            self._poll_seconds * 1000,
            self._press_debounce * 1000,
            self._release_debounce * 1000,
        )
        while not self._closing:
            try:
                now = self._clock()
                raw = self._read_pin()
                if raw is None:
                    # Сбой чтения: состояние не меняем, а отсчёт удержания
                    # сдвигаем, чтобы зависшее чтение не превратилось в
                    # «вечное нажатие» и poweroff на 30 с.
                    if stable and pressed_at is not None:
                        pressed_at = now
                    self._sleep(self._poll_seconds)
                    continue
                if raw != stable:
                    if raw != candidate:
                        candidate = raw
                        candidate_since = now
                    debounce = (
                        self._press_debounce if raw else self._release_debounce
                    )
                    if now - candidate_since >= debounce:
                        stable = candidate = raw
                        if raw:
                            pressed_at = candidate_since
                            hold_fired = False
                            log.info("GPIO: пин: нажатие")
                            self._on_press()
                        else:
                            log.info(
                                "GPIO: пин: отпускание через %.2f с",
                                max(0.0, now - (pressed_at or now)),
                            )
                            self._on_release()
                            pressed_at = None
                else:
                    candidate = raw
                # Удержание — от фактического нажатия, а не от edge.
                if (
                    stable
                    and not hold_fired
                    and pressed_at is not None
                    and now - pressed_at >= hold_after
                ):
                    hold_fired = True
                    self._on_held()
            except Exception:  # noqa: BLE001 - поток опроса не должен умирать
                log.exception("GPIO: сбой в потоке опроса пина, продолжаю")
            self._sleep(self._poll_seconds)

    def _button_pressed(self) -> bool:
        """Читает пин кнопки как страховку от потерянного ``when_released``.

        Бэкенд RPi.GPIO на Pi 3 может задерживать/терять edge отпускания, хотя
        чтение ``is_pressed`` остаётся корректным. При ошибке чтения считаем
        кнопку нажатой: так монитор удержания не завершит нажатие по сбою.
        """
        try:
            return bool(getattr(self._button, "is_pressed", True))
        except Exception:  # noqa: BLE001 - сбой чтения не должен ронять монитор
            return True

    def _read_pin(self) -> Optional[bool]:
        """Читает пин для потока опроса; ``None`` — ошибка (состояние не меняем).

        В отличие от :meth:`_button_pressed` ошибка здесь НЕ равна «нажато»:
        иначе зависшее чтение выглядело бы вечным удержанием и на 30 с
        выключило бы устройство.
        """
        try:
            value = getattr(self._button, "is_pressed", None)
            return bool(value) if value is not None else None
        except Exception as exc:  # noqa: BLE001 - поток опроса не роняем
            log.debug("GPIO: ошибка чтения пина: %s", exc)
            return None

    # --- обработчики -----------------------------------------------------

    def _on_press(self) -> None:
        """Нажатие: окно отклика, отметка времени, новое поколение и писк.

        Вспышку и писк здесь НЕ выполняем напрямую: метод вызывается из потока
        опроса пина, поэтому блокирующая обратная связь сдвинула бы
        определение отпускания. Одна задача (вспышка + писк) уходит в
        :meth:`_submit_feedback` и играет в фоне.
        """
        self._set_feedback_until(self._clock() + _FEEDBACK_SECONDS)
        with self._lock:
            self._pressed_at = self._clock()
            self._held = False
            self._press_seq += 1
            self._released_seq = None
        # Писк — здесь, а не на отпускании: подтверждение должно совпасть со
        # вспышкой LED. Удержание тоже начинается с писка (это «кнопка
        # услышана»), дальше по вехам идут фразы. Одна задача, а не две: очередь
        # вмещает один элемент и второй put вытеснил бы первый.
        self._submit_feedback(lambda: (self._press_feedback(), self._play_beep()))


    def _press_feedback(self) -> None:
        """Короткая вспышка на нажатие (выполняется в фоне)."""
        self.flash(1)  # визуальное подтверждение нажатия

    def _play_beep(self) -> None:
        """Писк короткого нажатия на громкости плеера + ``BEEP_BOOST``.

        Берём межпроцессный замок без ожидания: если в ``radio-web`` (или в
        этом же процессе) идёт объявление — писк пропускается, иначе второй
        ``pacat`` наложился бы на речь. Замок отпускается в ``finally``.
        """
        if self._beep is None:
            return
        lock = self._new_audio_lock(0.0)
        if not lock.acquire():
            log.debug("GPIO: писк пропущен — идёт объявление в другом процессе")
            return
        try:
            volume = min(100, (self._read_volume() or 0) + BEEP_BOOST)
            self._beep.start(volume)
        except Exception as exc:  # noqa: BLE001 - звук не должен ронять поток
            log.debug("GPIO: писк не сыграл: %s", exc)
        finally:
            lock.release()

    def prepare_hold_phrases(self) -> None:
        """Готовит в кеше фразы удержания и смены источника (в фоне).

        Синтез gTTS долгий и сетевой, поэтому запускается отдельным демон-потоком
        при старте сервиса: на вехах удержания файлы уже готовы и играются сразу.
        Кроме «выключения» прогреваем «Мой плейлист», «Плейлист» и «Радио <имя>»
        для каждой станции — иначе первое переключение звучит с задержкой.
        """
        prepare = getattr(self.actions, "prepare_phrase", None)
        if not callable(prepare):
            return
        for attr, text in (
            ("_poweroff_warn_path", POWEROFF_WARN_TEXT),
            ("_poweroff_path", POWEROFF_TEXT),
        ):
            try:
                path = prepare(text)
            except Exception as exc:  # noqa: BLE001 - озвучка не критична
                log.debug("GPIO: фраза %r не подготовлена: %s", text, exc)
                continue
            if path is not None:
                setattr(self, attr, path)
                log.info("GPIO: фраза %r подготовлена: %s", text, path)

        # Каталог в процессе radio-gpio может быть не загружен — читаем файл.
        stations_file = self._stations_file
        if stations_file is not None:
            try:
                station_catalog.load(stations_file)
            except Exception as exc:  # noqa: BLE001 - останутся встроенные станции
                log.warning("GPIO: не удалось прочитать каталог станций: %s", exc)

        texts = ["Мой плейлист", "Плейлист"]
        for station in station_catalog.STATIONS:
            name = getattr(station, "name", None)
            if name:
                texts.append(f"Радио {name}")

        ready = 0
        for index, text in enumerate(texts):
            try:
                path = prepare(text)
            except Exception as exc:  # noqa: BLE001 - одна фраза не критична
                log.warning("GPIO: фраза %r не подготовлена: %s", text, exc)
            else:
                if path is not None:
                    ready += 1
                else:
                    log.warning("GPIO: фраза %r не подготовлена", text)
            if index + 1 < len(texts):
                self._sleep(_PHRASE_PREPARE_PAUSE)
        log.info(
            "GPIO: фразы для переключения источника подготовлены (%d из %d)",
            ready,
            len(texts),
        )

    def _play_prepared(self, path) -> None:
        """Играет заранее подготовленный файл фразы (без gTTS в момент вехи).

        Фраза удержания — такое же объявление, как речь из ``radio-web``:
        берём тот же межпроцессный замок (``AudioLock``), иначе удержание кнопки
        во время погоды откроет второй ``pacat``. Ждём не больше
        ``_PREPARED_LOCK_MAX_WAIT`` (реакция на кнопку), занято — INFO и пропуск.
        """
        if path is None:
            return
        play = getattr(self.actions, "play_phrase", None)
        if not callable(play):
            return
        lock = self._new_audio_lock(self._prepared_lock_timeout())
        if not lock.acquire():
            log.info(
                "GPIO: объявление идёт в другом процессе, пропуск фразы: %s",
                path,
            )
            return
        try:
            play(path, duck=True)
        except Exception as exc:  # noqa: BLE001 - звук не должен ронять поток
            log.debug("GPIO: подготовленная фраза не сыграла: %s", exc)
        finally:
            lock.release()

    def _on_held(self) -> None:
        """Длинное нажатие: запускает монитор вех 2/20/30 с от нажатия."""
        with self._lock:
            if self._held:
                return
            if self._press_seq > 0 and self._released_seq == self._press_seq:
                # ``when_held`` приходит из отдельного HoldThread gpiozero и
                # может опоздать уже после ``_on_release``. Это нажатие уже
                # отпущено (и, возможно, учтено кликом) — новый монитор не нужен.
                log.info("GPIO: запоздавший when_held после отпускания — игнор")
                return
            # Вехи считаем от нажатия, а не от when_held (0.7 с): иначе первая
            # веха сдвигается на 2.7 с, а poweroff — на 30.7 с. Для нажатия,
            # которого не было (тесты/прямой вызов), отсчёт идёт от текущего
            # момента; ``_press_seq`` отличает t=0 от «нажатия не было».
            started = self._pressed_at if self._press_seq > 0 else self._clock()
            seq = self._press_seq
            self._held = True
            self._hold_action_done = False
        log.info(
            "GPIO: удержание взято (источник %.0f с, предупреждение %.0f с, "
            "выключение %.0f с)",
            self.config.source_hold_seconds,
            self.config.poweroff_warn_seconds,
            self.config.poweroff_hold,
        )
        thread = threading.Thread(
            target=self._hold_monitor,
            args=(started, seq),
            name="hold-monitor",
            daemon=True,
        )
        self._hold_thread = thread
        thread.start()

    def _hold_token_alive(self, seq: int) -> bool:
        """Живо ли нажатие ``seq``: не отпущено и не заменено новым нажатием."""
        with self._lock:
            return (
                self._held
                and seq == self._press_seq
                and self._released_seq != seq
            )

    def _hold_press_is_current(self, seq: int) -> bool:
        """То же ли это нажатие (отпускание его не отменяет).

        Нужно после блокирующего ``speak()``: отменить веху должно только
        НОВОЕ нажатие, а не отпускание — иначе жест «удержание 2 с» не
        срабатывает, если фраза длиннее остатка удержания.
        """
        with self._lock:
            return seq == self._press_seq

    def _hold_monitor(self, started: float, seq: int) -> None:
        """Следит за удержанием и срабатывает на вехах один раз.

        Отпускание сбрасывает ``_held`` (см. :meth:`_on_release`), новое нажатие
        увеличивает ``_press_seq`` — старый монитор видит чужой токен и выходит.
        На 2 с переключаем источник и озвучиваем его, на 20 с играем готовое
        предупреждение, на 30 с — «Выключение», пауза на фразу и poweroff.
        """
        source_done = False
        warn_done = False
        unpressed_polls = 0
        while True:
            # (1) Токен поколения: отпускание или новое нажатие останавливает
            # этот монитор, даже если он проспал/застрял в speak().
            if not self._hold_token_alive(seq):
                break
            # (2) Страховка от потерянного edge отпускания: RPi.GPIO может не
            # доставить ``when_released``, но чтение пина корректно. Одиночное
            # False — дребезг, подтверждаем двумя опросами (~0.2 с).
            if self._button_pressed():
                unpressed_polls = 0
            else:
                unpressed_polls += 1
                if unpressed_polls >= _MONITOR_RELEASE_POLLS:
                    log.warning(
                        "GPIO: монитор: кнопка отпущена (по пину) — "
                        "завершаю нажатие; поток опроса молчит"
                    )
                    self._finish_press()
                    break
            # (3) Все вехи — от момента нажатия.
            elapsed = self._clock() - started
            # (4) Выключение проверяем ПЕРВЫМ: speak() на прошлой вехе мог
            # блокироваться дольше guard'а, и удержание 36 с обязано выключить.
            if elapsed >= self.config.poweroff_hold:
                log.info("GPIO: веха %.0f с — выключение", elapsed)
                self._play_prepared(self._poweroff_path)
                self._sleep(_POWEROFF_PHRASE_DELAY)
                try:
                    self.actions.poweroff()
                except Exception as exc:  # noqa: BLE001 - выключение не роняем
                    log.error("GPIO: poweroff не удался: %s", exc)
                break
            # (5) Вехи смены источника и предупреждения.
            if not source_done and elapsed >= self.config.source_hold_seconds:
                source_done = True
                with self._lock:
                    self._hold_action_done = True
                log.info("GPIO: веха %.0f с — смена источника", elapsed)
                try:
                    label = self.actions.source_target_label()
                except Exception as exc:  # noqa: BLE001 - переключение всё равно нужно
                    log.warning("GPIO: целевой источник не определён: %s", exc)
                    label = None
                if label:
                    speak_started = time.monotonic()
                    try:
                        # Сначала договариваем фразу, только потом переключаем:
                        # пользователь должен услышать, куда переходим.
                        self.actions.speak(label)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("GPIO: источник не озвучен: %s", exc)
                    speak_elapsed = time.monotonic() - speak_started
                    # speak() блокирующий: за это время могло прийти НОВОЕ
                    # нажатие — тогда чужой источник не переключаем. Отпускание
                    # же веху не отменяет: пользователь уже удержал 2 с, а
                    # озвучка сама длится дольше, чем остаток удержания
                    # (на практике «источник не переключаем» на каждом 2-3 с).
                    if not self._hold_press_is_current(seq):
                        log.info(
                            "GPIO: нажатие сменилось новым во время озвучки — "
                            "источник не переключаем"
                        )
                        break
                else:
                    speak_elapsed = 0.0
                try:
                    self.actions.toggle_source()
                    log.info(
                        "GPIO: сказали %r за %.2f с, переключили источник",
                        label or "—",
                        speak_elapsed,
                    )
                except Exception as exc:  # noqa: BLE001 - жест не должен ронять поток
                    log.warning("GPIO: смена источника не удалась: %s", exc)
            if not warn_done and elapsed >= self.config.poweroff_warn_seconds:
                warn_done = True
                log.info("GPIO: веха %.0f с — предупреждение", elapsed)
                self._play_prepared(self._poweroff_warn_path)
            if elapsed > self.config.poweroff_hold + _HOLD_OVERRUN_SECONDS:
                # Последняя страховка (почти недостижима: poweroff выше
                # срабатывает раньше). Отпускание потерялось — не выключаем по
                # ошибке, но и не крутим монитор вечно. ``_hold_action_done``
                # ставим, чтобы отпускание не превратилось в клик.
                log.warning(
                    "GPIO: удержание дольше %.0f с — монитор остановлен без poweroff",
                    self.config.poweroff_hold,
                )
                with self._lock:
                    self._hold_action_done = True
                    self._held = False
                break
            # (6) Спим шаг опроса.
            self._sleep(_HOLD_POLL_SECONDS)

    def _finish_press(self) -> None:
        """Завершает текущее нажатие: удержание либо учёт клика.

        Единая точка для ``when_released`` и страховки монитора по чтению пина.
        События могут прийти оба и в любом порядке, поэтому ``_released_seq``
        гасит повторное завершение того же поколения нажатия (иначе был бы
        двойной клик).

        На удержании ничего не озвучиваем и не выключаем: все вехи отработал
        монитор, а завершение лишь останавливает его (и помечает поколение).
        """
        if self._closing:
            # Сервис остановлен: позднее отпускание не должно включить жест.
            return
        with self._lock:
            if self._released_seq == self._press_seq:
                # Это нажатие уже завершено (монитор или when_released успели
                # раньше) — второй клик не начисляем.
                return
            held = self._held
            acted = self._hold_action_done
            self._held = False
            self._hold_action_done = False
            self._released_seq = self._press_seq
            duration = self._clock() - self._pressed_at

        if acted:
            log.info("GPIO: удержание завершено (%.1f с)", duration)
            return

        # Долгое нажатие без вехи не должно кликнуть — иначе смена станции
        # вместо удержания. Проверяем и при ``held=False``: ``when_held`` мог
        # не прийти вовсе, а по длительности это всё равно удержание.
        if duration >= self.config.source_hold_seconds:
            log.warning(
                "GPIO: удержание %.1f с без вехи — считаем удержанием, "
                "без клика",
                duration,
            )
            return

        if held:
            # when_held срабатывает уже на hold_time (0.7 с), но первая веха —
            # смена источника (2 с). Нажатие, не дошедшее до вехи, — это клик:
            # иначе всё, что длится 0.7–2 с, не делает ничего.
            log.info(
                "GPIO: нажатие %.1f с — короче первой вехи, считаем кликом",
                duration,
            )

        with self._lock:
            self._click_count += 1
            if self._click_timer is not None:
                self._click_timer.cancel()
            self._click_timer = threading.Timer(self.config.click_window, self._resolve_clicks)
            self._click_timer.daemon = True
            self._click_timer.start()

    def _on_release(self) -> None:
        """Отпускание кнопки: тонкий вызов :meth:`_finish_press`."""
        self._finish_press()

    def _resolve_clicks(self) -> None:
        """Разбирает накопленные короткие нажатия в жест."""
        if self._closing:
            return
        with self._lock:
            count = self._click_count
            self._click_count = 0
            self._click_timer = None

        action = GESTURES.get(count)
        try:
            if action == "next":
                self.actions.next()
                if getattr(self.controller, "source", None) == "radio":
                    self.actions.speak_current()
            elif action == "play_pause":
                self.actions.play_pause()
            elif action in ("volume_down", "volume_up"):
                delta = -self.volume_step if action == "volume_down" else self.volume_step
                self.actions.volume_step(delta)
                self.actions.speak_volume()
        except Exception:  # noqa: BLE001 - поток Timer не должен умирать молча
            log.exception("GPIO: жест %r (нажатий %d) не выполнен", action, count)
        if count > 0:
            # Столько вспышек, сколько было нажатий (не больше 3) — в фоне.
            flashes = min(count, 3)
            self._submit_feedback(lambda: self.flash(flashes))

    # --- фон обратной связи (бип/вспышки вне потока кнопки) ---------------

    def _submit_feedback(self, job: Callable[[], object]) -> None:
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

    def _read_volume(self) -> Optional[int]:
        """Текущая громкость без изменения (``None``, если прочитать нельзя).

        Громкость отдаёт только порт ``ButtonActions``: кнопка не должна знать
        про ``MPDController`` (раньше здесь был запасной путь ``controller.mpd``).
        """
        try:
            value = getattr(self.actions, "volume", None)
            if callable(value):
                value = value()
            return int(value) if value is not None else None
        except Exception:  # noqa: BLE001 - чтение не критично для писка
            return None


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
        """Освобождает ресурсы GPIO (сначала останавливает опрос и удержание)."""
        self._closing = True
        # Таймер клика — первым: поток/монитор уже не должны включить жест
        # после остановки сервиса (_finish_press и _resolve_clicks это тоже
        # проверяют).
        if self._click_timer is not None:
            self._click_timer.cancel()
        watcher = self._watcher_thread
        if watcher is not None and watcher.is_alive():
            self._watch_stopped.wait(timeout=1.0)
            watcher.join(timeout=1.0)
        self._watcher_thread = None
        with self._lock:
            self._held = False  # ДО закрытия устройств: монитор удержания выйдет
            self._feedback_until = 0.0
        thread = self._hold_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._hold_thread = None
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
        if self._beep is not None:
            stop = getattr(self._beep, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001 - звук не критичен
                    pass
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
    controller: "StatusSource",
    config: Optional[GPIOConfig] = None,
    *,
    net_check: Optional[Callable[[], bool]] = None,
    announcing: Optional[Callable[[], bool]] = None,
    clock: Callable[[], float] = time.monotonic,
    net_poll: float = _NET_POLL_SECONDS,
    status_poll: float = _STATUS_POLL_SECONDS,
) -> Callable[[], str]:
    """Возвращает чистое НЕпадающее отображение «состояние → имя для LED».

    Приоритет как в :func:`radio.led.state_from_status`: объявление > нет сети >
    пауза > источник. Все сигналы берутся из порта :class:`~radio.gpio_ports.StatusSource`
    (``status()``, ``source``, ``is_announcing()``) — без прямого доступа к MPD;
    при отсутствии сигнала и при любом исключении возвращается ``paused`` —
    поток LED не должен падать.

    ``status_poll`` — как часто реально спрашивать плеер (сек). Индикатор тикает
    каждые 50 мс, но состояние меняется редко: без кэша это 20 запросов в
    секунду к MPD. ``0`` (или меньше) выключает кэш — удобно в тестах.

    Шаблоны ``buffering``/``error`` этот провайдер не выставляет: их источников
    в приложении пока нет (см. :mod:`radio.led`).
    """
    check_net = net_check or default_has_network
    net_cache: dict = {"at": None, "ok": True}
    status_cache: dict = {"at": None, "value": {}}

    def _player_status() -> dict:
        now = clock()
        last = status_cache["at"]
        if status_poll <= 0:
            return controller.player_status() or {}
        if last is None or (now - last) >= status_poll:
            status_cache["value"] = controller.player_status() or {}
            status_cache["at"] = now
        return status_cache["value"]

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
            state = _player_status()
            source = getattr(controller, "source", led.STATE_RADIO)
            return led.state_from_status(
                state, source=source, has_network=True, announcing=False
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
    from .config import load_config
    from .control import RadioController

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
    workers = Workers()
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
            stations_file=getattr(app_config.paths, "stations_file", None),
        )
        # Фразы удержания (gTTS) готовим в фоне: запуск сервиса не задерживаем.
        workers.spawn("gpio-phrases", gesture.prepare_hold_phrases)
        workers.register("gesture", gesture.close)
        # Кнопку ведёт опрос пина (edge-события RPi.GPIO на этом Pi теряются).
        gesture.start_watching()
        indicator = (indicator_factory or led.LedIndicator)(
            led_device, provider, feedback=gesture.feedback_active
        )
        indicator.start()
        workers.register("indicator", indicator.stop)
        log.info(
            "GPIO: служба запущена (button=%s, led=%s, источник %.0f с, "
            "выключение %.0f с)",
            gpio_config.button_pin,
            gpio_config.led_pin,
            gpio_config.source_hold_seconds,
            gpio_config.poweroff_hold,
        )
        _idle(iterations, sleep)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("GPIO: служба остановлена")
        stragglers = workers.stop_all()
        if stragglers:
            log.warning("GPIO: не остановились потоки: %s", ", ".join(stragglers))
        if gesture is None and led_device is not None:
            _safe_close(led_device)
    return 0


if __name__ == "__main__":  # pragma: no cover - точка входа сервиса
    sys.exit(run())
