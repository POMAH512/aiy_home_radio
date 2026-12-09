"""Межпроцессный замок объявлений: файл, таймаут и интеграция с control.

Ключевой инвариант: ``radio-web`` и ``radio-gpio`` - разные процессы, поэтому
второе объявление не должно начинаться, пока первое не закончилось, даже если
у каждого процесса свой ``RadioController``/``AudioSession``.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path
from typing import Any

from radio.announcer import Announcer
from radio.audio.ducking import AnnouncingFlag, MusicPauser
from radio.audio.lock import ENV_AUDIO_LOCK, AudioLock
from radio.audio.session import AudioSession
from radio.config import AudioConfig, Config
from radio.control import RadioController


class _FakeMPD:
    """Минимальный MPD для объявлений: громкость и пустая очередь."""

    def __init__(self, volume: int = 50) -> None:
        self._volume = volume
        self.paused = 0
        self.played = 0

    def volume(self) -> int:
        return self._volume

    def status(self) -> dict:
        return {"state": "play"}

    def current(self) -> dict:
        return {}

    def queue(self) -> list:
        return []

    def locked(self):
        return contextlib.nullcontext()

    def pause(self) -> None:
        self.paused += 1

    def play(self) -> None:
        self.played += 1


class _FakeTTS:
    """Заглушка TTS: запоминает синтез и проигрывание."""

    sample = Path("/tmp/audio-lock-sample.mp3")

    def __init__(self) -> None:
        self.synthesized = []
        self.played = []
        self.fail = None

    def synthesize(self, text):
        self.synthesized.append(text)
        if self.fail is not None:
            raise self.fail
        return self.sample

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        self.played.append((str(path), duck, volume))

    def ducked(self):
        return contextlib.nullcontext()


class _FakeBeep:
    """Заглушка писка."""

    def __init__(self) -> None:
        self.played = []

    def play(self, volume=None) -> None:
        self.played.append(volume)


def _controller(lock_path: Path, timeout: float = 30.0):
    """RadioController с подменёнными MPD/TTS/писком и заданным путём замка."""
    cfg = Config(
        audio=AudioConfig(lock_path=str(lock_path), lock_timeout=timeout)
    )
    ctrl = RadioController(cfg)
    ctrl.mpd = _FakeMPD()
    ctrl.tts = _FakeTTS()
    # Пересобираем аудио-обвязку под подменённые MPD/TTS (в бою они не меняются).
    ctrl._pauser = MusicPauser(ctrl.mpd, lambda: ctrl.source)
    ctrl._announcer = AnnouncingFlag()
    ctrl._session = AudioSession(ctrl.tts, ctrl._pauser, ctrl._announcer)
    ctrl.announcer = Announcer(
        cfg,
        ctrl.tts,
        ctrl.mpd,
        ctrl._session,
        label_provider=ctrl._current_source_label,
        beep=_FakeBeep(),
    )
    return ctrl


# --- сам замок -----------------------------------------------------------


def test_acquire_release_and_file_survives(tmp_path) -> None:
    """Замок берётся/отпускается, файл НЕ удаляется (нет гонки на inode)."""
    path = tmp_path / "audio.lock"
    lock = AudioLock(path)

    assert lock.acquire() is True
    assert lock.locked is True
    lock.release()
    assert lock.locked is False
    assert path.exists(), "файл замка не должен удаляться при освобождении"

    assert lock.acquire() is True
    lock.release()


def test_second_instance_is_blocked_until_release(tmp_path) -> None:
    """Второе взятие (отдельный fd) не проходит, после release - проходит."""
    path = tmp_path / "audio.lock"
    first = AudioLock(path)
    second = AudioLock(path)

    assert first.acquire() is True
    assert second.acquire() is False
    assert second.locked is False

    first.release()
    assert second.acquire() is True
    second.release()


def test_timeout_waits_and_returns_false(tmp_path) -> None:
    """Второй acquire ждёт не меньше timeout и возвращает False."""
    path = tmp_path / "audio.lock"
    first = AudioLock(path)
    assert first.acquire() is True
    second = AudioLock(path, timeout=0.25)

    began = time.monotonic()
    acquired = second.acquire()
    elapsed = time.monotonic() - began

    assert acquired is False
    assert elapsed >= 0.25, f"ждал всего {elapsed:.3f} с"
    assert elapsed < 1.25, f"ждал слишком долго: {elapsed:.3f} с"
    first.release()


def test_context_manager_releases(tmp_path) -> None:
    """``with`` отпускает замок даже при исключении."""
    path = tmp_path / "audio.lock"

    with AudioLock(path) as acquired:
        assert acquired is True
        assert AudioLock(path).acquire() is False

    assert AudioLock(path).acquire() is True


def test_env_overrides_default_path(tmp_path, monkeypatch) -> None:
    """RADIO_AUDIO_LOCK переопределяет путь по умолчанию."""
    path = tmp_path / "env-audio.lock"
    monkeypatch.setenv(ENV_AUDIO_LOCK, str(path))

    lock = AudioLock()
    assert lock.path == path
    assert lock.acquire() is True
    lock.release()
    assert path.exists()


# --- control: объявления и писк ------------------------------------------


def test_speak_is_skipped_when_lock_busy(tmp_path, caplog) -> None:
    """Занятый межпроцессный замок: второй speak молчит и не бросает."""
    path = tmp_path / "audio.lock"
    held = AudioLock(path)
    assert held.acquire() is True

    ctrl = _controller(path, timeout=0.1)
    with caplog.at_level(logging.INFO):
        ctrl.speak("Погода")  # не должно бросить

    assert ctrl.tts.synthesized == []
    assert ctrl.tts.played == []
    assert any("другом процессе" in rec.getMessage() for rec in caplog.records)
    held.release()


def test_play_sample_is_skipped_when_lock_busy(tmp_path) -> None:
    """Джингл расписания подчиняется тому же межпроцессному замку."""
    path = tmp_path / "audio.lock"
    sample = tmp_path / "ding.mp3"
    sample.write_bytes(b"x")
    held = AudioLock(path)
    assert held.acquire() is True

    ctrl = _controller(path, timeout=0.1)
    ctrl.play_sample(sample)

    assert ctrl.tts.played == []
    held.release()


def test_beep_is_skipped_when_lock_busy(tmp_path) -> None:
    """Писк не вклинивается в объявление, идущее в другом процессе."""
    path = tmp_path / "audio.lock"
    held = AudioLock(path)
    assert held.acquire() is True

    ctrl = _controller(path)
    ctrl.beep()

    assert ctrl.announcer.beep_service.played == []
    held.release()


def test_speak_releases_lock_on_exception(tmp_path) -> None:
    """Исключение внутри объявления не оставляет замок взятым (finally)."""
    path = tmp_path / "audio.lock"
    ctrl = _controller(path)
    ctrl.tts.fail = RuntimeError("синтез упал")

    ctrl.speak("Погода")  # control глотает ошибку

    assert ctrl.tts.played == []
    probe = AudioLock(path)
    assert probe.acquire() is True
    probe.release()


def test_two_controllers_serialize_across_processes(tmp_path) -> None:
    """Два независимых RadioController (как web и gpio) не говорят одновременно."""
    path = tmp_path / "audio.lock"
    first = _controller(path)
    entered = threading.Event()
    release = threading.Event()

    def slow_synthesize(text):
        entered.set()
        release.wait(3.0)
        return first.tts.sample

    first.tts.synthesize = slow_synthesize
    thread = threading.Thread(target=lambda: first.speak("Долгое объявление"))
    thread.start()
    try:
        assert entered.wait(2.0), "первый speak не дошёл до синтеза"

        second = _controller(path, timeout=0.1)
        second.speak("Погода")  # замок занят первым процессом - пропуск
        assert second.tts.synthesized == []
        assert second.tts.played == []
    finally:
        release.set()
        thread.join(timeout=3.0)
    assert not thread.is_alive()

    # После освобождения второй контроллер снова может объявлять.
    second.speak("Погода")
    assert second.tts.synthesized == ["Погода"]


# --- Announcer напрямую: замок и писк -------------------------------------


def _announcer(
    lock_path: Path,
    timeout: float = 0.1,
    flag: Any = None,
) -> Announcer:
    """Сервис объявлений без RadioController (явные зависимости)."""
    cfg = Config(audio=AudioConfig(lock_path=str(lock_path), lock_timeout=timeout))
    tts = _FakeTTS()
    mpd = _FakeMPD()
    session = AudioSession(
        tts,
        MusicPauser(mpd, lambda: "radio"),
        flag if flag is not None else AnnouncingFlag(),
    )
    return Announcer(cfg, tts, mpd, session, beep=_FakeBeep())


def test_announcer_speak_takes_interprocess_lock(tmp_path) -> None:
    """Занятый чужим процессом замок: Announcer.speak молчит и не бросает."""
    path = tmp_path / "announcer.lock"
    announcer = _announcer(path)
    held = AudioLock(path)
    assert held.acquire() is True
    try:
        announcer.speak("Погода")
    finally:
        held.release()

    assert announcer.tts.synthesized == []
    assert announcer.tts.played == []


def test_announcer_beep_skipped_while_announcing(tmp_path) -> None:
    """Писк не запускается, пока сервис считает, что идёт объявление."""
    flag = AnnouncingFlag()
    announcer = _announcer(tmp_path / "announcer.lock", flag=flag)
    with flag:
        announcer.beep()

    assert announcer.beep_service.played == []
