#!/usr/bin/env python3
"""Терминальный тест кнопки: счёт нажатий подряд, длительность и звук.

Счёт СЕРИЙНЫЙ: нажатия, разделённые паузой короче ``--gap`` (по умолчанию 1 с),
считаются подряд; пауза длиннее — счёт обнуляется, следующее нажатие снова первое.
Звук: после короткого нажатия — короткий писк; во время удержания — непрерывный
тон той громкости, которая сейчас стоит (громкость не меняем, звук идёт через тот
же выход PulseAudio, что и музыка). Удержание печатает прогресс и итог.
Ctrl+C — сводка за сессию.

Пин может держать только один процесс, поэтому на время теста сервис кнопки
останавливаем (иначе gpiozero не сможет занять GPIO):

    systemctl --user stop radio-gpio
    /home/pi/radio/.venv/bin/python tools/button_test.py
    systemctl --user start radio-gpio
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import wave

DEFAULT_PIN = 23
DEFAULT_HOLD = 0.7
DEFAULT_BOUNCE = 0.05
DEFAULT_GAP = 1.0
PROGRESS_STEP = 0.5

SOUND_RATE = 44100
BEEP_SECONDS = 0.05
BEEP_FREQ = 2637.0
BEEP_BOOST = 20
BEEP_AMPLITUDE = 0.9
TONE_SECONDS = 35.0
TONE_FREQ = 882.0
SOUND_FREQ = TONE_FREQ  # значение по умолчанию для write_wav
SOUND_AMPLITUDE = 0.35
WAV_DIR = "/tmp"

RAMP_STEP = 1
RAMP_INTERVAL = 0.5
RAMP_MAX_SECONDS = 30.0

API = "http://127.0.0.1:8083"
CLICK_WINDOW = 0.4


def classify(duration: float, hold: float) -> str:
    """Классификация нажатия: ``long`` (длительность >= порога) или ``short``."""
    return "long" if float(duration) >= float(hold) else "short"


class Stats:
    """Счётчики и длительности нажатий за всю сессию (чистая логика)."""

    def __init__(self) -> None:
        self.short = 0
        self.long = 0
        self.durations = []  # type: list[float]
        self.long_durations = []  # type: list[float]

    def add(self, duration: float, hold: float) -> str:
        """Учитывает нажатие и возвращает его тип (``short``/``long``)."""
        value = float(duration)
        kind = classify(value, hold)
        self.durations.append(value)
        if kind == "long":
            self.long += 1
            self.long_durations.append(value)
        else:
            self.short += 1
        return kind

    @property
    def total(self) -> int:
        return self.short + self.long

    def counters(self) -> str:
        return "за сессию: %d (коротких %d, долгих %d)" % (
            self.total, self.short, self.long,
        )

    def summary(self) -> str:
        if not self.durations:
            return "нажатий не было"
        avg = sum(self.durations) / len(self.durations)
        return "%s | мин %.2f с, макс %.2f с, среднее %.2f с" % (
            self.counters(), min(self.durations), max(self.durations), avg,
        )


class Series:
    """Счёт нажатий подряд: пауза длиннее ``gap`` обнуляет серию."""

    def __init__(self, gap: float = DEFAULT_GAP) -> None:
        self.gap = float(gap)
        self.count = 0
        self.last = 0.0

    def add(self, duration: float, hold: float, now: float) -> tuple:
        """Учитывает нажатие; возвращает ``(тип, счёт, была_ли_пауза)``."""
        kind = classify(duration, hold)
        if kind == "long":
            # Удержание — отдельный жест, серию кликов оно закрывает.
            was_open = self.count > 0
            self.count = 0
            self.last = now
            return kind, 0, was_open
        expired = bool(self.count and (now - self.last) > self.gap)
        if expired:
            self.count = 0
        self.count += 1
        self.last = now
        return kind, self.count, expired

    def expire(self, now: float) -> int:
        """Обнуляет серию, если пауза истекла; возвращает прежний счёт."""
        if self.count and (now - self.last) > self.gap:
            count = self.count
            self.count = 0
            return count
        return 0


class Printer:
    """Печать строк из разных потоков без перемешивания."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __call__(self, text: str) -> None:
        with self._lock:
            print(text, flush=True)


def write_wav(path: str, seconds: float, freq: float = SOUND_FREQ,
              amplitude: float = SOUND_AMPLITUDE, rate: int = SOUND_RATE) -> str:
    """Пишет моно-16бит WAV с синусом.

    Частота подгоняется под целое число периодов на секунду (``rate / period``),
    поэтому повтор секундного блока идёт без разрыва фазы. На краях вырезки —
    короткие фейды, чтобы не было щелчка.
    """
    period = max(1, int(round(rate / float(freq))))
    scale = float(amplitude) * 32767.0
    unit = [int(math.sin(2.0 * math.pi * i / period) * scale) for i in range(period)]
    frames = int(rate * float(seconds))
    samples = (unit * (frames // len(unit) + 1))[:frames]
    fade = min(len(samples) // 2, int(rate * 0.01))
    for i in range(fade):
        k = i / fade
        samples[i] = int(samples[i] * k)
        samples[-1 - i] = int(samples[-1 - i] * k)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(array.array("h", samples).tobytes())
    return path


def find_player():
    """Ищет проигрыватель WAV: paplay (PulseAudio) → ffplay → aplay."""
    for name in ("paplay", "ffplay", "aplay"):
        if shutil.which(name):
            return name
    return None


def parse_mpc_volume(text: str):
    """Громкость из вывода ``mpc status`` («volume:  3%»); ``None`` если нет."""
    match = re.search(r"volume:\s*(\d+)%", str(text or ""))
    return int(match.group(1)) if match else None


def beep_volume(volume):
    """Громкость писка: на ``BEEP_BOOST`` пунктов выше текущей, не выше 100%."""
    if volume is None:
        return None
    return max(0, min(100, int(volume) + BEEP_BOOST))


def read_volume():
    """Текущая громкость MPD в процентах — тот уровень, что слышен сейчас."""
    try:
        out = subprocess.run(["mpc", "status"], capture_output=True, text=True, timeout=2)
        volume = parse_mpc_volume(out.stdout)
        if volume is not None:
            return volume
    except Exception:  # noqa: BLE001 - mpc может отсутствовать
        pass
    try:
        from mpd import MPDClient  # есть в venv на Pi

        client = MPDClient()
        client.timeout = 1
        client.connect("localhost", 6600)
        try:
            value = client.status().get("volume")
        finally:
            client.close()
        return int(value) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def parse_mpc_state(text: str):
    """Состояние MPD из ``mpc status``: ``playing``/``paused``/``stopped``."""
    match = re.search(r"\[(playing|paused|stopped)\]", str(text or ""))
    return match.group(1) if match else None


def mpd_state():
    """Текущее состояние воспроизведения (``None`` если MPD недоступен)."""
    try:
        out = subprocess.run(["mpc", "status"], capture_output=True, text=True, timeout=2)
        return parse_mpc_state(out.stdout)
    except Exception:  # noqa: BLE001
        return None


def volume_step(delta: int):
    """Меняет громкость MPD на ``delta`` (mpc сам держит границы 0..100)."""
    try:
        subprocess.run(["mpc", "volume", "%+d" % int(delta)],
                       capture_output=True, text=True, timeout=2)
    except Exception:  # noqa: BLE001
        return None
    return read_volume()


def api_post(path: str, body=None):
    """POST в веб-приложение: та же логика, что у жестов сервиса кнопки."""
    data = b"{}" if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        API + path, data=data, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=8) as resp:
            return resp.status, resp.read().decode("utf-8")[:120]
    except Exception as exc:  # noqa: BLE001 - приложение может быть недоступно
        return None, str(exc)[:100]


def current_label():
    """Что играет сейчас: ``(текст, источник)`` по ``/api/now``.

    Для радио — имя станции (приложение кладёт его в ``title``), для трека — название.
    """
    try:
        with urllib.request.urlopen(API + "/api/now", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(data, dict):
        return None, None
    source = data.get("source")
    title = str(data.get("title") or "").strip()
    return (title or None), source


def gesture_path(count: int, state):
    """Действие по числу кликов: ``(описание, путь API)``; ``(None, None)`` — нет."""
    if count == 1:
        return "следующий", "/api/next"
    if count == 2:
        if state == "playing":
            return "пауза", "/api/pause"
        return "играть", "/api/play"
    if count == 3:
        return "смена источника", "/api/source"
    return None, None


class Sound:
    """Писк и тон текущей громкости: ничего не регулируем, только играем."""

    def __init__(self, enabled: bool = True, directory: str = WAV_DIR) -> None:
        self.player = find_player() if enabled else None
        self.error = ""
        self.beep_path = ""
        self.tone_path = ""
        self._tone = None
        if not enabled:
            self.error = "звук выключен (--no-sound)"
            return
        if self.player is None:
            self.error = "не найден paplay/ffplay/aplay — звука не будет"
            return
        try:
            self.beep_path = write_wav("%s/button_test_beep.wav" % directory,
                                       BEEP_SECONDS, BEEP_FREQ,
                                       amplitude=BEEP_AMPLITUDE)
            self.tone_path = write_wav("%s/button_test_tone.wav" % directory,
                                       TONE_SECONDS, TONE_FREQ)
        except Exception as exc:  # noqa: BLE001
            self.error = "не удалось создать WAV: %s" % exc
            self.player = None
            return
        self.volume = read_volume()

    def _command(self, path: str, volume=None):
        if self.player == "paplay":
            command = ["paplay"]
            if volume is not None:
                # paplay --volume в PA_VOLUME (65536 = 100%): та же громкость, что у MPD.
                level = max(0, min(65536, int(65536 * float(volume) / 100.0)))
                command.append("--volume=%d" % level)
            command.append(path)
            return command
        if self.player == "ffplay":
            return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path]
        return ["aplay", "-q", path]

    def beep(self) -> None:
        if not self.player:
            return
        try:
            subprocess.Popen(self._command(self.beep_path, beep_volume(read_volume())),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001 - звук не критичен
            pass

    def tone_start(self) -> None:
        if not self.player or self._tone is not None:
            return
        try:
            self._tone = subprocess.Popen(
                self._command(self.tone_path, read_volume()),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            self._tone = None

    def tone_stop(self) -> None:
        tone, self._tone = self._tone, None
        if tone is None:
            return
        try:
            tone.terminate()
            tone.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        self.tone_stop()


class Announcer:
    """Озвучка громкости штатным TTS приложения (gTTS)."""

    def __init__(self, enabled: bool = True) -> None:
        self.tts = None
        self.error = ""
        if not enabled:
            self.error = "озвучка выключена (--no-tts)"
            return
        try:
            src = "/home/pi/radio/src"
            if src not in sys.path:
                sys.path.insert(0, src)
            from radio.config import load_config
            from radio.tts import TTS

            path = os.environ.get("RADIO_CONFIG") or "/home/pi/radio/config.yaml"
            config = load_config(path if os.path.isfile(path) else None)
            self.tts = TTS(config.audio, config.paths.voice_cache_dir, config.net)
        except Exception as exc:  # noqa: BLE001 - на dev-машине радио может не быть
            self.error = "TTS недоступен: %s" % exc

    def say_async(self, text) -> None:
        """Говорит текст в фоне: gTTS синтезирует несколько секунд."""
        tts = self.tts
        if tts is None or not text:
            return

        def worker() -> None:
            try:
                # Громкость объявления = текущая громкость плеера (как слышим музыку).
                tts.speak(str(text), volume=read_volume())
            except Exception as exc:  # noqa: BLE001
                print("   (озвучка не удалась: %s)" % str(exc)[:100], flush=True)

        threading.Thread(target=worker, name="tts", daemon=True).start()

    def say_volume_async(self, volume) -> None:
        """Говорит громкость в фоне (после удержания)."""
        if volume is None:
            return
        self.say_async("Громкость %d" % int(volume))


def run(args: argparse.Namespace) -> int:
    try:
        from gpiozero import Button
    except Exception as exc:  # noqa: BLE001 - на dev-машине gpiozero может не быть
        print("gpiozero недоступен: %s" % exc)
        return 2

    printer = Printer()
    stats = Stats()
    series = Series(args.gap)
    sound = Sound(enabled=not args.no_sound)
    announcer = Announcer(enabled=not args.no_tts)
    state = {"t0": 0.0, "mode": None}
    ramp = {"stop": threading.Event(), "thread": None, "direction": -1}
    clicks = {"count": 0, "timer": None}
    pressed = threading.Event()
    stop = threading.Event()

    def announce_current(force: bool = False) -> None:
        """Проговаривает, что играет: станцию (радио) или трек после смены источника.

        Даём приложению/MPD секунду переключиться, затем читаем ``/api/now``.
        ``force`` — озвучить и локальный трек (переключение на плейлист).
        """

        def worker() -> None:
            time.sleep(1.0)
            label, source = current_label()
            if not label:
                return
            if force or source == "radio":
                printer("   говорит: %s" % label)
                announcer.say_async(label)

        threading.Thread(target=worker, name="announce-now", daemon=True).start()

    def fire_gesture() -> None:
        """Окно кликов истекло: выполняем жест по их числу."""
        count, clicks["count"] = clicks["count"], 0
        if count <= 0:
            return
        description, path = gesture_path(count, mpd_state())
        if path is None or args.no_gestures:
            if path is not None:
                printer("   → жест %d (%s): управление выключено" % (count, description))
            else:
                printer("   → жест %d: нет действия" % count)
            return
        code, body = api_post(path)
        printer("   → жест %d: %s — %s" % (count, description, code or body))
        # Смена источника (3 клика) — озвучиваем всегда; смена станции на радио
        # (1 клик «вперёд» в радио-режиме) — тоже. Переход по трекам плейлиста молчит.
        if code == 200 and count in (1, 3):
            announce_current(force=(count == 3))

    def cancel_clicks() -> None:
        """Удержание закрывает серию кликов (как в приложении)."""
        timer, clicks["timer"] = clicks["timer"], None
        if timer is not None:
            timer.cancel()
        clicks["count"] = 0

    def schedule_click() -> None:
        timer, clicks["timer"] = clicks["timer"], None
        if timer is not None:
            timer.cancel()
        clicks["count"] += 1
        timer = threading.Timer(args.click_window, fire_gesture)
        timer.daemon = True
        clicks["timer"] = timer
        timer.start()

    def on_press() -> None:
        state["t0"] = time.monotonic()
        pressed.set()
        printer("\u25bc нажата")

    def start_ramp() -> None:
        """Разгон: шаг 5 каждые 0.4 с, направление чередуется от удержания к удержанию."""
        ramp["direction"] *= -1
        direction = ramp["direction"]
        ramp["stop"].clear()

        def worker() -> None:
            started = time.monotonic()
            arrow = "\u2191" if direction > 0 else "\u2193"
            while pressed.is_set() and not ramp["stop"].is_set():
                if time.monotonic() - started >= RAMP_MAX_SECONDS:
                    break
                volume = volume_step(direction * RAMP_STEP)
                printer("   %s громкость %s%%"
                        % (arrow, "-" if volume is None else volume))
                if pressed.wait(RAMP_INTERVAL):
                    break

        ramp["thread"] = threading.Thread(target=worker, name="ramp", daemon=True)
        ramp["thread"].start()

    def on_hold() -> None:
        """Порог удержания: на паузе — тон, при музыке — разгон громкости."""
        cancel_clicks()
        playing = mpd_state() == "playing"
        state["mode"] = "ramp" if playing else "tone"
        if playing:
            printer("   \u25b6 музыка играет — меняю громкость")
            start_ramp()
        else:
            sound.tone_start()
            printer("   \u25b6 пауза — тон на текущей громкости")

    def on_release() -> None:
        pressed.clear()
        ramp["stop"].set()
        sound.tone_stop()
        mode, state["mode"] = state["mode"], None
        now = time.monotonic()
        duration = now - state["t0"]
        kind, count, expired = series.add(duration, args.hold, now)
        stats.add(duration, args.hold)
        if kind == "long":
            printer("\u25b2 ДОЛГОЕ %.2f с   | серия сброшена" % duration)
            if mode == "ramp":
                volume = read_volume()
                printer("   громкость %s%% — говорю" % volume)
                announcer.say_volume_async(volume)
        else:
            sound.beep()
            printer("\u25b2 короткое %.2f с | подряд: %d" % (duration, count))
            schedule_click()

    def progress_loop() -> None:
        """Пока кнопка нажата — печатает, сколько уже держится."""
        while not stop.is_set():
            if not pressed.wait(0.05):
                continue
            start = state["t0"]
            while pressed.is_set() and not stop.is_set():
                time.sleep(PROGRESS_STEP)
                if not pressed.is_set():
                    break
                if state["mode"] == "ramp":
                    continue  # шаги громкости печатает сам разгон
                # Страховка: событие отпускания могло потеряться (дребезг/залипание).
                try:
                    down = bool(button.is_pressed)
                except Exception:  # noqa: BLE001
                    down = True
                if not down:
                    printer("   (отпускание по уровню: событие не пришло)")
                    on_release()
                    break
                printer("   \u2026 держится %.1f с" % (time.monotonic() - start))

    def gap_loop() -> None:
        """Печатает обнуление серии, когда пауза превысила порог."""
        while not stop.is_set():
            time.sleep(0.1)
            if pressed.is_set():
                continue
            count = series.expire(time.monotonic())
            if count:
                printer("\u2014 пауза: серия из %d нажатий, счёт обнулён" % count)

    try:
        button = Button(
            args.pin,
            hold_time=args.hold,
            bounce_time=args.bounce,
            pull_up=not args.pull_down,
        )
    except Exception as exc:  # noqa: BLE001 - пин занят другим сервисом
        print("GPIO занят или недоступен: %s" % exc)
        print("Остановите сервис кнопки: systemctl --user stop radio-gpio")
        return 2

    button.when_pressed = on_press
    button.when_released = on_release
    button.when_held = on_hold
    try:
        built = time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(__file__)))
    except Exception:  # noqa: BLE001 - только для шапки
        built = "?"
    print("сборка: %s (после заливки перезапускай программу)" % built, flush=True)
    print("Кнопка GPIO%d | hold=%.2f с, bounce=%.2f с, %s | сброс серии после %.1f с | "
          "окно жестов %.2f с | звук: %s | озвучка: %s | Ctrl+C — итог"
          % (args.pin, args.hold, args.bounce,
             "pull-down" if args.pull_down else "pull-up", args.gap,
             args.click_window,
             sound.player or sound.error,
             "TTS (gTTS)" if announcer.tts is not None else announcer.error),
          flush=True)

    threads = [threading.Thread(target=gap_loop, name="gap", daemon=True)]
    if not args.no_progress:
        threads.append(threading.Thread(target=progress_loop, name="hold-progress", daemon=True))
    for thread in threads:
        thread.start()

    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        pressed.clear()
        sound.close()
        try:
            button.close()
        except Exception:  # noqa: BLE001
            pass
    print("\n" + stats.summary(), flush=True)
    return 0


def level_mode(pin: int) -> int:
    """Сырой уровень пина через ``raspi-gpio get``: видно, возвращается ли линия.

    Пин при этом не занимается, поэтому режим работает и при запущенном
    ``radio-gpio``: нажал — уровень сменился, отпустил — должен вернуться.
    """
    import re

    print("Сырой уровень GPIO%d (raspi-gpio get), Ctrl+C — стоп" % pin, flush=True)
    last = None
    started = time.monotonic()
    try:
        while True:
            try:
                out = subprocess.run(
                    ["raspi-gpio", "get", str(pin)],
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
            except Exception as exc:  # noqa: BLE001
                print("raspi-gpio недоступен: %s" % exc)
                return 2
            match = re.search(r"level=(\d)", out)
            if match:
                level = match.group(1)
                if level != last:
                    print("t=%.2f  %s" % (time.monotonic() - started, out), flush=True)
                    last = level
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    print("\nконец наблюдения уровня", flush=True)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Счёт нажатий кнопки и длительность удержания")
    parser.add_argument("--pin", type=int, default=DEFAULT_PIN, help="GPIO-пин кнопки")
    parser.add_argument("--hold", type=float, default=DEFAULT_HOLD,
                        help="порог долгого нажатия, секунды")
    parser.add_argument("--bounce", type=float, default=DEFAULT_BOUNCE,
                        help="антидребезг, секунды")
    parser.add_argument("--gap", type=float, default=DEFAULT_GAP,
                        help="пауза, после которой счёт нажатий обнуляется")
    parser.add_argument("--pull-down", action="store_true",
                        help="кнопка подтянута к земле (по умолчанию pull-up)")
    parser.add_argument("--no-progress", action="store_true",
                        help="не печатать прогресс во время удержания")
    parser.add_argument("--no-sound", action="store_true", help="без писка и тона")
    parser.add_argument("--no-tts", action="store_true",
                        help="не озвучивать громкость после удержания")
    parser.add_argument("--click-window", type=float, default=CLICK_WINDOW,
                        help="окно, в котором клики считаются одной серией")
    parser.add_argument("--no-gestures", action="store_true",
                        help="только считать клики, НЕ управлять плеером")
    parser.add_argument("--level", action="store_true",
                        help="только печатать сырой уровень пина (диагностика)")
    args = parser.parse_args(argv)
    if args.level:
        return level_mode(args.pin)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
