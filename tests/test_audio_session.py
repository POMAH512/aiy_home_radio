"""Тесты AudioSession, MusicPauser, AnnouncingFlag и BeepService."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from radio.audio import beep as beep_mod
from radio.audio.beep import BeepService
from radio.audio.ducking import AnnouncingFlag, MusicPauser
from radio.audio.session import AudioSession


class _Transport:
    """Фейковый MPD: состояние и журнал pause/play."""

    def __init__(self, state: str = "play", status_error: Exception = None) -> None:
        self.state = state
        self.status_error = status_error
        self.events = []

    def status(self):
        if self.status_error is not None:
            raise self.status_error
        return {"state": self.state}

    def pause(self) -> None:
        self.state = "pause"
        self.events.append("pause")

    def play(self) -> None:
        self.state = "play"
        self.events.append("play")


# --- MusicPauser ---------------------------------------------------------

def test_pauser_skips_radio() -> None:
    """source=radio → MPD не паузим."""
    transport = _Transport()
    with MusicPauser(transport, lambda: "radio"):
        pass
    assert transport.events == []


def test_pauser_skips_when_playlist_is_paused() -> None:
    """playlist+pause → паузу не ставим и не возобновляем."""
    transport = _Transport(state="pause")
    with MusicPauser(transport, lambda: "playlist"):
        pass
    assert transport.events == []


def test_pauser_pauses_and_resumes_playlist() -> None:
    """playlist+play → pause, затем play."""
    transport = _Transport()
    seen = []
    with MusicPauser(transport, lambda: "playlist"):
        seen.append(transport.state)
    assert seen == ["pause"]
    assert transport.events == ["pause", "play"]


def test_pauser_nested_does_not_resume_early() -> None:
    """Вложенные объявления: пауза один раз, возврат — на последнем выходе."""
    transport = _Transport()
    pauser = MusicPauser(transport, lambda: "playlist")
    with pauser:
        with pauser:
            assert transport.events == ["pause"]
        # Внутреннее объявление закончилось — музыка ещё на паузе.
        assert transport.events == ["pause"]
        assert transport.state == "pause"
    assert transport.events == ["pause", "play"]


def test_pauser_mpd_error_is_not_propagated() -> None:
    """Ошибка чтения MPD не пробрасывается и не паузит."""
    transport = _Transport(status_error=RuntimeError("MPD недоступен"))
    with MusicPauser(transport, lambda: "playlist"):
        pass
    assert transport.events == []


def test_pauser_resumes_even_if_pause_raises() -> None:
    """Как прежний _with_pause: увидели play — на выходе пробуем play."""
    transport = _Transport()

    def boom() -> None:
        raise RuntimeError("pause не удался")

    transport.pause = boom  # type: ignore[method-assign]
    with MusicPauser(transport, lambda: "playlist"):
        pass
    assert transport.events == ["play"]


# --- AnnouncingFlag ------------------------------------------------------

def test_announcing_flag_nested_and_exception() -> None:
    """Вложенность держит флаг, исключение гарантированно снимает глубину."""
    flag = AnnouncingFlag()
    with flag:
        assert flag.active and flag.depth == 1
        with flag:
            assert flag.active and flag.depth == 2
            with pytest.raises(RuntimeError):
                with flag:
                    assert flag.depth == 3
                    raise RuntimeError("boom")
            assert flag.depth == 2
        assert flag.depth == 1
    assert not flag.active and flag.depth == 0


# --- AudioSession --------------------------------------------------------

class _Player:
    def __init__(self) -> None:
        self.events = []

    def play_file(self, path, duck=False, volume=None) -> None:
        self.events.append(("play_file", str(path), duck, volume))


def test_session_speak_pauses_then_plays_then_resumes() -> None:
    """Порядок: pause → play_file(duck=True) → play."""
    transport = _Transport()
    player = _Player()
    session = AudioSession(
        player, MusicPauser(transport, lambda: "playlist"), AnnouncingFlag()
    )

    session.speak(Path("phrase.mp3"), 60)

    assert transport.events[0] == "pause"
    assert player.events == [("play_file", "phrase.mp3", True, 60)]
    assert transport.events == ["pause", "play"]
    assert session.is_announcing is False


def test_session_resumes_after_play_file_exception() -> None:
    """Исключение в play_file не оставляет MPD на паузе."""
    transport = _Transport()

    class _BoomPlayer:
        def play_file(self, path, duck=False, volume=None) -> None:
            raise RuntimeError("плеер упал")

    session = AudioSession(
        _BoomPlayer(), MusicPauser(transport, lambda: "playlist"), AnnouncingFlag()
    )

    with pytest.raises(RuntimeError):
        session.speak(Path("phrase.mp3"), 40)

    assert transport.events == ["pause", "play"]


def test_session_announcing_visible_during_play() -> None:
    """Во время play_file announcer.active истинно."""
    transport = _Transport()
    seen = []

    class _Player:
        def play_file(self, path, duck=False, volume=None) -> None:
            seen.append(session.is_announcing)

    session = AudioSession(
        _Player(), MusicPauser(transport, lambda: "radio"), AnnouncingFlag()
    )
    session.speak(Path("phrase.mp3"), 50)
    assert seen == [True]
    assert session.is_announcing is False


# --- BeepService ---------------------------------------------------------

def _patch_pipeline(monkeypatch, captured, *, error=None):
    def build(player, path, volume=None, duration=None, pad_ms=None, **kwargs):
        captured["player"] = player
        captured["volume"] = volume
        captured["duration"] = duration
        captured["pad_ms"] = pad_ms
        return ["ffmpeg"]

    def run(ffmpeg_command, pacat_command):
        captured["ran"] = True
        if error is not None:
            raise error
        return True

    monkeypatch.setattr(beep_mod, "build_play_command", build)
    monkeypatch.setattr(beep_mod, "build_pacat_command", lambda _latency: ["pacat"])
    monkeypatch.setattr(beep_mod, "run_pipeline", run)


def test_beep_volume_is_clamped(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(250)
    assert captured == {
        "player": "ffmpeg",
        "volume": 100,
        "duration": None,
        "pad_ms": 0,
        "ran": True,
    }

    service.play(-5)
    assert captured["volume"] == 0
    service.play(None)
    assert captured["volume"] is None


def test_beep_pipeline_error_is_not_propagated(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_pipeline(monkeypatch, captured, error=RuntimeError("pacat упал"))
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)  # не должно бросить
    assert captured["ran"] is True


def test_beep_creates_missing_wav(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_pipeline(monkeypatch, captured)
    path = tmp_path / "nested" / "beep.wav"
    service = BeepService(path=path)

    service.play(30)

    assert path.is_file() and path.stat().st_size > 0


def test_beep_start_does_not_block(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    service = BeepService(path=tmp_path / "beep.wav")

    def slow_play(volume=None) -> None:
        started.set()
        release.wait(timeout=2.0)

    monkeypatch.setattr(service, "play", slow_play)
    began = time.monotonic()
    service.start(40)
    elapsed = time.monotonic() - began

    assert elapsed < 0.5
    assert started.wait(timeout=1.0)
    assert service.active
    release.set()
    deadline = time.monotonic() + 1.0
    while service.active and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not service.active


def test_beep_stop_and_close_are_safe(tmp_path) -> None:
    service = BeepService(path=tmp_path / "beep.wav")
    service.stop()
    service.close()
    service.start(10)
