"""Тесты AudioSession, MusicPauser, AnnouncingFlag и BeepService."""

from __future__ import annotations

import logging
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from radio.audio import beep as beep_mod
from radio.audio.beep import BeepService
from radio.audio.ducking import AnnouncingFlag, MusicPauser
from radio.audio.errors import TTSError
from radio.audio.session import AudioSession
from radio.audio.stream import PcmStreamError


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
    """Вложенные объявления: пауза один раз, возврат - на последнем выходе."""
    transport = _Transport()
    pauser = MusicPauser(transport, lambda: "playlist")
    with pauser:
        with pauser:
            assert transport.events == ["pause"]
        # Внутреннее объявление закончилось - музыка ещё на паузе.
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
    """Как прежний _with_pause: увидели play - на выходе пробуем play."""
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

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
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
        def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
            seen.append(session.is_announcing)

    session = AudioSession(
        _Player(), MusicPauser(transport, lambda: "radio"), AnnouncingFlag()
    )
    session.speak(Path("phrase.mp3"), 50)
    assert seen == [True]
    assert session.is_announcing is False


# --- AudioSession.speak_text: пофразовое объявление -----------------------

class _Counter:
    """Контекстный менеджер со счётчиками входов/выходов."""

    def __init__(self) -> None:
        self.enters = 0
        self.exits = 0

    def __enter__(self):
        self.enters += 1
        return self

    def __exit__(self, *exc_info) -> bool:
        self.exits += 1
        return False


class _MultiPlayer:
    """Плеер: считает ducking-контексты и записывает проигранные файлы."""

    def __init__(self) -> None:
        self.played = []
        self.duck = _Counter()

    def ducked(self):
        return self.duck

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        self.played.append((path, duck, volume))


def test_speak_text_one_pause_one_duck_for_all_phrases() -> None:
    """N фраз: пауза и duck открываются ОДИН раз на всё объявление."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())
    text = (
        "Первая длинная фраза объявления для проверки.\n"
        "Вторая длинная фраза объявления для проверки."
    )

    session.speak_text(lambda phrase: f"path:{phrase}", text, 60, gap_ms=0)

    assert [item[0] for item in player.played] == [
        "path:Первая длинная фраза объявления для проверки.",
        "path:Вторая длинная фраза объявления для проверки.",
    ]
    # Внутри объявления play_file идёт без собственного ducking'а.
    assert all(item[1] is False for item in player.played)
    assert all(item[2] == 60 for item in player.played)
    assert (pauser.enters, pauser.exits) == (1, 1)
    assert (player.duck.enters, player.duck.exits) == (1, 1)
    assert session.is_announcing is False


def test_speak_text_synthesizes_first_phrase_before_pausing() -> None:
    """Первая фраза синтезируется, пока музыка ещё играет (pauser=0)."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())
    order = []

    def synth(phrase: str) -> str:
        order.append(("synth", pauser.enters))
        return phrase

    original_play = player.play_file

    def play(path, duck=False, volume=None, **kwargs) -> None:
        order.append(("play", pauser.enters))
        original_play(path, duck=duck, volume=volume, **kwargs)

    player.play_file = play

    text = (
        "Первая длинная фраза объявления для проверки.\n"
        "Вторая длинная фраза объявления для проверки."
    )
    session.speak_text(synth, text, 50, gap_ms=0)

    assert order[0] == ("synth", 0)  # синтез до паузы
    # Первая фраза уже играет под паузой (префетч следующей мог начаться
    # раньше - порядок synth/play соседних фраз не важен).
    first_play = next(item for item in order if item[0] == "play")
    assert first_play == ("play", 1)


def test_speak_text_announcer_active_from_first_synthesis() -> None:
    """LED «объявление» горит уже во время синтеза первой фразы."""
    player = _MultiPlayer()
    session = AudioSession(player, _Counter(), AnnouncingFlag())
    seen = []

    def synth(phrase: str) -> str:
        seen.append(session.is_announcing)
        return phrase

    session.speak_text(
        synth,
        "Очень длинная первая фраза объявления для проверки.",
        40,
        gap_ms=0,
    )

    assert seen == [True]
    assert session.is_announcing is False


def test_speak_text_first_synthesis_failure_leaves_music_untouched() -> None:
    """Сбой синтеза первой фразы: ни паузы, ни ducking'а, ошибка наружу."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())

    def boom(phrase: str) -> str:
        raise TTSError("нет сети")

    with pytest.raises(TTSError, match="нет сети"):
        session.speak_text(boom, "Длинная фраза объявления для проверки.", 60)

    assert pauser.enters == 0 and pauser.exits == 0
    assert player.duck.enters == 0 and player.duck.exits == 0
    assert player.played == []
    assert session.is_announcing is False


def test_speak_text_duck_false_skips_ducking() -> None:
    """``duck=False`` (приветствие) не открывает ducking, но пауза остаётся."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())

    session.speak_text(
        lambda phrase: phrase,
        "Длинная фраза объявления для проверки.",
        40,
        gap_ms=0,
        duck=False,
    )

    assert player.duck.enters == 0
    assert pauser.enters == 1
    assert len(player.played) == 1



# --- BeepService ---------------------------------------------------------

def _patch_which(monkeypatch, available):
    """Подменяет поиск в PATH: доступны только имена из ``available``."""
    monkeypatch.setattr(
        beep_mod.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in available else None,
    )


def _patch_native_run(monkeypatch, captured, *, returncodes=None):
    """Ловит вызовы нативных проигрывателей (``subprocess.run``)."""
    codes = dict(returncodes or {})

    def run(command, **kwargs):
        captured.setdefault("commands", []).append(list(command))
        return SimpleNamespace(returncode=codes.get(command[0], 0))

    monkeypatch.setattr(beep_mod.subprocess, "run", run)
    return run


def _patch_pipeline(monkeypatch, captured, *, error=None):
    def build(player, path, volume=None, duration=None, pad_ms=None, **kwargs):
        captured["player"] = player
        captured["volume"] = volume
        captured["duration"] = duration
        captured["pad_ms"] = pad_ms
        return ["ffmpeg"]

    def run(ffmpeg_command, pacat_command, timeout=None):
        captured["ran"] = True
        captured["timeout"] = timeout
        if error is not None:
            raise error
        return True

    monkeypatch.setattr(beep_mod, "build_play_command", build)
    monkeypatch.setattr(
        beep_mod,
        "build_pacat_command",
        lambda _latency, *_args, **_kwargs: ["pacat"],
    )
    monkeypatch.setattr(beep_mod, "run_pipeline", run)


@pytest.mark.parametrize(
    "volume, expected",
    [
        (0, 0),
        (20, 38326),
        (50, 52016),
        (100, 65536),
        (250, 65536),
        (-5, 0),
    ],
)
def test_beep_paplay_volume_scaled_to_pa_volume(
    tmp_path, monkeypatch, volume, expected
) -> None:
    """Громкость 0..100 → кубическая PA_VOLUME 0..65536 в ``paplay --volume``."""

    captured = {}
    _patch_which(monkeypatch, {"paplay", "aplay"})
    _patch_native_run(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(volume)

    assert captured["commands"] == [
        ["paplay", f"--volume={expected}", str(tmp_path / "beep.wav")]
    ]


def test_beep_prefers_paplay_over_aplay_and_pipeline(tmp_path, monkeypatch) -> None:
    """При наличии paplay играет только он: ни aplay, ни ffmpeg|pacat."""
    captured = {}
    _patch_which(monkeypatch, {"paplay", "aplay"})
    _patch_native_run(monkeypatch, captured)
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(40)

    assert [c[0] for c in captured["commands"]] == ["paplay"]
    assert "ran" not in captured


def test_beep_uses_aplay_when_paplay_missing(tmp_path, monkeypatch) -> None:
    """Нет paplay - нативный путь через ``aplay -q`` (без ffmpeg)."""
    captured = {}
    _patch_which(monkeypatch, {"aplay"})
    _patch_native_run(monkeypatch, captured)
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(70)

    assert captured["commands"] == [
        ["aplay", "-q", str(tmp_path / "beep.wav")]
    ]
    assert "ran" not in captured


def test_beep_falls_back_to_aplay_when_paplay_fails(tmp_path, monkeypatch) -> None:
    """paplay есть, но упал - пробуем aplay, а не сразу ffmpeg."""
    captured = {}
    _patch_which(monkeypatch, {"paplay", "aplay"})
    _patch_native_run(monkeypatch, captured, returncodes={"paplay": 1})
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(30)

    assert [c[0] for c in captured["commands"]] == ["paplay", "aplay"]
    assert "ran" not in captured


def test_beep_pipeline_only_without_native_players(tmp_path, monkeypatch) -> None:
    """ffmpeg|pacat - только когда нет ни paplay, ни aplay."""
    captured = {}
    _patch_which(monkeypatch, set())
    _patch_native_run(monkeypatch, captured)
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)

    assert captured.get("commands", []) == []
    assert captured["ran"] is True
    assert captured["volume"] == 50
    assert captured["timeout"] == 5.0


def test_beep_volume_is_clamped(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_which(monkeypatch, {"paplay"})
    _patch_native_run(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(250)
    assert captured["commands"][-1][1] == "--volume=65536"

    service.play(-5)
    assert captured["commands"][-1][1] == "--volume=0"

    service.play(None)
    assert captured["commands"][-1] == ["paplay", str(tmp_path / "beep.wav")]


def test_beep_pipeline_error_is_not_propagated(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_which(monkeypatch, set())
    _patch_native_run(monkeypatch, captured)
    _patch_pipeline(monkeypatch, captured, error=RuntimeError("pacat упал"))
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)  # не должно бросить
    assert captured["ran"] is True


def test_beep_native_error_is_not_propagated(tmp_path, monkeypatch) -> None:
    """Сбой/отсутствие нативных плееров не роняет вызов (уходим в фолбэк)."""
    captured = {}

    def boom(command, **kwargs):
        raise OSError("нет сервера PulseAudio")

    _patch_which(monkeypatch, {"paplay", "aplay"})
    monkeypatch.setattr(beep_mod.subprocess, "run", boom)
    _patch_pipeline(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)
    assert captured["ran"] is True


def test_beep_creates_missing_wav(tmp_path, monkeypatch) -> None:
    captured = {}
    _patch_which(monkeypatch, {"paplay"})
    _patch_native_run(monkeypatch, captured)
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

class _FakeProcess:
    """Заглушка процесса ``pacat``: копит записанное в stdin."""

    def __init__(self):
        self.written = bytearray()
        self.closed = False
        self.returncode = 0
        self.stdin = self

    def write(self, data):
        self.written.extend(data)
        return len(data)

    def close(self):
        self.closed = True

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_beep_spawns_new_pacat_process_per_press(tmp_path, monkeypatch) -> None:
    """Каждое нажатие - свой короткий процесс: писки не копятся в очереди."""
    _patch_which(monkeypatch, {"pacat"})
    processes = []
    commands = []

    def popen(cmd, **kw):
        commands.append(list(cmd))
        proc = _FakeProcess()
        processes.append(proc)
        return proc

    monkeypatch.setattr(beep_mod.subprocess, "Popen", popen)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(30)
    service.play(60)

    assert len(commands) == 2
    assert all("--playback" in cmd for cmd in commands)
    assert processes[0].closed and processes[1].closed
    assert service._scaled_pcm(30) in bytes(processes[0].written)
    assert service._scaled_pcm(60) in bytes(processes[1].written)
    service.close()


def _latency_of(command) -> int:
    """Значение ``--latency-msec`` из команды ``pacat`` (0 - флага нет)."""
    parts = list(command)
    if "--latency-msec" not in parts:
        return 0
    return int(parts[parts.index("--latency-msec") + 1])


def test_beep_pacat_latency_is_small_by_default(tmp_path, monkeypatch) -> None:
    """Латентность писка мала (200 мс, как буфер sink), а не 500: иначе писк ждёт буфер."""
    _patch_which(monkeypatch, {"pacat"})
    commands = []
    monkeypatch.setattr(
        beep_mod.subprocess,
        "Popen",
        lambda cmd, **kw: commands.append(list(cmd)) or _FakeProcess(),
    )
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)
    service.play(50)
    assert _latency_of(commands[0]) == 200

    explicit = BeepService(path=tmp_path / "beep.wav", latency_ms=250)
    monkeypatch.setattr(explicit, "_ensure_wav", lambda: True)
    explicit.play(50)
    assert _latency_of(commands[1]) == 250
    service.close()
    explicit.close()


def test_beep_pacat_failure_falls_back_to_native(tmp_path, monkeypatch) -> None:
    """Неудача pacat (код возврата) - пробуем нативный проигрыватель."""
    _patch_which(monkeypatch, {"pacat", "paplay"})
    proc = _FakeProcess()
    proc.returncode = 1
    monkeypatch.setattr(beep_mod.subprocess, "Popen", lambda cmd, **kw: proc)
    captured = {}
    _patch_native_run(monkeypatch, captured)
    service = BeepService(path=tmp_path / "beep.wav")
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(40)

    assert [c[0] for c in captured.get("commands", [])] == ["paplay"]
    service.close()


def test_beep_pcm_volume_scales_samples(tmp_path) -> None:
    """Громкость 50 → половина амплитуды в PCM (без PA и новых потоков)."""
    service = BeepService(path=tmp_path / "beep.wav")
    raw = service._beep_pcm()
    half = service._scaled_pcm(50)

    assert len(raw) == len(half)
    peak_raw = max(abs(v) for v in struct.unpack("<%dh" % (len(raw) // 2), raw))
    peak_half = max(abs(v) for v in struct.unpack("<%dh" % (len(half) // 2), half))
    assert peak_half == int(peak_raw * 0.5)


def test_beep_shared_is_one_instance_per_process(tmp_path, monkeypatch) -> None:
    """Кнопка и controller.beep используют один экземпляр сервиса."""
    _patch_which(monkeypatch, {"pacat"})
    monkeypatch.setattr(BeepService, "_shared", None)
    first = BeepService.shared(path=tmp_path / "a.wav")
    second = BeepService.shared(path=tmp_path / "b.wav")
    assert first is second


def test_beep_warm_does_not_spawn_process(tmp_path, monkeypatch) -> None:
    """Прогрев готовит PCM/WAV и не открывает поток (иначе снова очередь)."""
    _patch_which(monkeypatch, {"pacat"})
    commands = []
    monkeypatch.setattr(
        beep_mod.subprocess,
        "Popen",
        lambda cmd, **kw: commands.append(list(cmd)) or _FakeProcess(),
    )
    service = BeepService(path=tmp_path / "beep.wav")

    assert service.warm() is True
    assert service.warm() is True
    assert commands == []
    assert service._pcm is not None
    service.close()
def test_beep_ducks_music_around_play(tmp_path, monkeypatch) -> None:
    """Писк приглушает музыку на своё время: провал карты не слышен."""
    _patch_which(monkeypatch, {"pacat"})
    events = []

    class _Duck:
        def __enter__(self):
            events.append("duck")
            return self

        def __exit__(self, *exc_info):
            events.append("unduck")
            return False

    def popen(cmd, **kw):
        events.append("spawn")
        return _FakeProcess()

    monkeypatch.setattr(beep_mod.subprocess, "Popen", popen)
    service = BeepService(path=tmp_path / "beep.wav", ducker=lambda: _Duck())
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)

    assert events == ["duck", "spawn", "unduck"]
    service.close()


def test_beep_survives_broken_ducker(tmp_path, monkeypatch) -> None:
    """Сломанный ducking не мешает писку."""
    _patch_which(monkeypatch, {"pacat"})
    proc = _FakeProcess()
    monkeypatch.setattr(beep_mod.subprocess, "Popen", lambda cmd, **kw: proc)

    def boom():
        raise RuntimeError("pactl упал")

    service = BeepService(path=tmp_path / "beep.wav", ducker=boom)
    monkeypatch.setattr(service, "_ensure_wav", lambda: True)

    service.play(50)
    assert service._scaled_pcm(50)[:200] in bytes(proc.written)
    service.close()


# --- сигнал отказа синтеза (Р2Д2) -----------------------------------------

def test_speak_text_error_sound_on_first_phrase_failure() -> None:
    """Первая фраза не синтезировалась: сигнал под коротким duck'ом, музыки не касаемся."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())

    def synth(phrase: str) -> str:
        raise RuntimeError("нет сети")

    with pytest.raises(RuntimeError):
        session.speak_text(
            synth, "Длинная фраза для объявления.", 40,
            error_sound="r2d2.mp3",
        )

    assert (pauser.enters, pauser.exits) == (0, 0)  # MPD не паузили
    assert player.played == [("r2d2.mp3", False, 40)]
    assert (player.duck.enters, player.duck.exits) == (1, 1)  # duck сигнала
    assert session.is_announcing is False


def test_speak_text_error_sound_mid_sequence_restores_duck() -> None:
    """Сбой второй фразы: сигнал под общим duck'ом, затем всё снимается."""
    player = _MultiPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())
    calls = {"n": 0}

    def synth(phrase: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("429")
        return phrase

    text = (
        "Первая длинная фраза объявления для проверки.\n"
        "Вторая длинная фраза объявления для проверки.\n"
        "Третья длинная фраза объявления для проверки."
    )
    with pytest.raises(RuntimeError):
        session.speak_text(synth, text, 50, gap_ms=0, error_sound="r2d2.mp3")

    played = [item[0] for item in player.played]
    assert played[0].startswith("Первая")
    assert played[-1] == "r2d2.mp3"
    assert "Третья" not in " ".join(played)  # остаток не читаем
    assert (pauser.enters, pauser.exits) == (1, 1)
    assert player.duck.enters == player.duck.exits  # ничего не оставили приглушённым
    assert session.is_announcing is False


def test_speak_text_without_error_sound_is_silent_on_failure() -> None:
    """Без error_sound при сбое ничего не играем, но duck снимаем."""
    player = _MultiPlayer()
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    def synth(phrase: str) -> str:
        raise RuntimeError("нет сети")

    with pytest.raises(RuntimeError):
        session.speak_text(synth, "Длинная фраза объявления.", 40)

    assert player.played == []
    assert (player.duck.enters, player.duck.exits) == (0, 0)


# --- AudioSession.speak_text: единый PCM-поток -----------------------------

_TEXT_TWO = (
    "Первая длинная фраза объявления для проверки.\n"
    "Вторая длинная фраза объявления для проверки."
)


class _StreamWriter:
    """Фейковый PcmWriter: копит PCM и отмечает закрытие в общем журнале."""

    def __init__(self, events: list) -> None:
        self.events = events
        self.chunks = []
        self.silences = []
        self.closed = False

    def write(self, data) -> None:
        self.chunks.append(data)

    def write_silence(self, ms) -> None:
        self.silences.append(ms)

    def close(self) -> int:
        self.closed = True
        self.events.append("writer.close")
        return 0


class _StreamPlayer:
    """Плеер с единым потоком: один writer на объявление."""

    def __init__(self) -> None:
        self.duck = _Counter()
        self.events = []
        self.writers = []
        self.streamed = []
        self.played = []

    def ducked(self):
        return self.duck

    def open_writer(self):
        writer = _StreamWriter(self.events)
        self.writers.append(writer)
        return writer

    def stream_file(self, path, writer, volume=None) -> None:
        self.streamed.append((str(path), volume))
        writer.write(b"pcm")

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        self.played.append((str(path), duck, volume))
        self.events.append(("play_file", str(path)))


class _PadPlayer(_MultiPlayer):
    """Пофразовый плеер: запоминает kwargs play_file."""

    def __init__(self) -> None:
        super().__init__()
        self.kwargs = []

    def play_file(self, path, duck=False, volume=None, **kwargs) -> None:
        self.kwargs.append(dict(kwargs))
        super().play_file(path, duck=duck, volume=volume, **kwargs)


def test_speak_text_streams_all_phrases_through_one_writer() -> None:
    """Все фразы идут в ОДИН поток; writer закрывается, play_file не зовётся."""
    player = _StreamPlayer()
    pauser = _Counter()
    session = AudioSession(player, pauser, AnnouncingFlag())

    session.speak_text(lambda phrase: f"path:{phrase}", _TEXT_TWO, 60, gap_ms=20)

    assert len(player.writers) == 1
    assert player.played == []
    assert [item[0] for item in player.streamed] == [
        "path:Первая длинная фраза объявления для проверки.",
        "path:Вторая длинная фраза объявления для проверки.",
    ]
    assert all(item[1] == 60 for item in player.streamed)
    writer = player.writers[0]
    assert writer.closed
    assert writer.chunks == [b"pcm", b"pcm"]
    assert writer.silences == [20]  # пауза только между фразами
    assert (pauser.enters, pauser.exits) == (1, 1)
    assert (player.duck.enters, player.duck.exits) == (1, 1)


def test_speak_text_use_stream_false_goes_per_phrase() -> None:
    """``use_stream=False`` - пофразовый путь даже у потокового плеера.

    Так играет приветствие: на холодном старте общий поток залипает после
    паузы между фразами, а пайплайн по фразе работает.
    """
    player = _StreamPlayer()
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    session.speak_text(
        lambda phrase: f"path:{phrase}",
        _TEXT_TWO,
        60,
        gap_ms=20,
        duck=False,
        use_stream=False,
    )

    assert player.writers == []  # поток не открывался
    assert player.streamed == []
    assert [item[0] for item in player.played] == [
        "path:Первая длинная фраза объявления для проверки.",
        "path:Вторая длинная фраза объявления для проверки.",
    ]


def test_speak_text_closes_stream_before_error_sound() -> None:
    """Сбой синтеза: поток закрыт ДО сигнала отказа (иначе сигнал в очередь)."""
    player = _StreamPlayer()
    session = AudioSession(player, _Counter(), AnnouncingFlag())
    calls = {"n": 0}

    def synth(phrase: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("429")
        return f"path:{phrase}"

    with pytest.raises(RuntimeError):
        session.speak_text(
            synth, _TEXT_TWO, 50, gap_ms=0, error_sound="r2d2.mp3"
        )

    assert len(player.writers) == 1
    assert player.writers[0].closed
    assert player.events.index("writer.close") < player.events.index(
        ("play_file", "r2d2.mp3")
    )


def test_speak_text_without_stream_support_uses_old_play_file() -> None:
    """Плеер без stream_file: прежний пофразовый путь с pad_ms=0/wait_pad=False."""
    player = _PadPlayer()
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    session.speak_text(lambda phrase: f"path:{phrase}", _TEXT_TWO, 55, gap_ms=0)

    assert len(player.played) == 2
    assert player.kwargs == [
        {"pad_ms": 0, "wait_pad": False},
        {"pad_ms": 0, "wait_pad": False},
    ]


def test_speak_text_falls_back_when_stream_cannot_open(caplog) -> None:
    """pacat не стартовал: объявление не теряем - идём пофразовым путём."""
    player = _PadPlayer()

    def open_writer():
        raise RuntimeError("pacat не запустился")

    player.open_writer = open_writer  # type: ignore[method-assign]
    player.stream_file = lambda *a, **k: pytest.fail("поток не открылся")  # type: ignore[attr-defined]
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    with caplog.at_level(logging.WARNING):
        session.speak_text(lambda phrase: f"path:{phrase}", _TEXT_TWO, 55, gap_ms=0)

    assert len(player.played) == 2
    assert any("PCM-поток не открылся" in r.getMessage() for r in caplog.records)


class _FlakyStreamPlayer(_StreamPlayer):
    """Плеер, у которого запись рвётся (зависший ``pacat``) заданное число раз.

    :param failures: сколько попыток записи рвётся;
    :param skip: сколько первых вызовов пропустить (фраза, которая сыграла).
    """

    def __init__(self, failures: int = 1, skip: int = 0) -> None:
        super().__init__()
        self.failures = failures
        self.skip = skip
        self.attempts = []

    def stream_file(self, path, writer, volume=None) -> None:
        self.attempts.append((str(path), id(writer)))
        if self.failures > 0 and len(self.attempts) > self.skip:
            self.failures -= 1
            # Часть фразы успела уйти в поток до зависания.
            writer.write(b"partial")
            raise PcmStreamError("запись в pacat зависла (>10 с)")
        super().stream_file(path, writer, volume)


def test_speak_text_reopens_stream_and_repeats_phrase(monkeypatch, caplog) -> None:
    """Зависшая запись: поток переоткрывается, фраза повторяется в новом.

    Железный случай (24.10.2026): ALSA-sink залипает, ``pacat`` перестаёт
    читать stdin. После его убийства следующий поток звучит нормально, поэтому
    хвост объявления не теряем, а повторяем фразу.
    """
    monkeypatch.setattr("radio.audio.session.STREAM_RESTART_PAUSE", 0.0)
    player = _FlakyStreamPlayer(failures=1, skip=1)
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    with caplog.at_level(logging.WARNING):
        session.speak_text(lambda phrase: f"path:{phrase}", _TEXT_TWO, 60, gap_ms=20)

    # Первый поток умер, второй довёл объявление.
    assert len(player.writers) == 2
    assert player.writers[0].closed
    assert player.writers[1].closed
    assert player.writers[0].chunks == [b"pcm", b"partial"]
    assert player.writers[1].chunks == [b"pcm"]
    # Вторая фраза прозвучала дважды: оборванная попытка и повтор.
    first, second = _TEXT_TWO.split("\n")
    assert [item[0] for item in player.attempts] == [
        f"path:{first}",
        f"path:{second}",
        f"path:{second}",
    ]
    assert [item[0] for item in player.streamed] == [
        f"path:{first}",
        f"path:{second}",
    ]
    assert any("переоткрываю" in r.getMessage() for r in caplog.records)


def test_speak_text_stops_reopening_when_stream_keeps_failing(
    monkeypatch, caplog
) -> None:
    """Повтор тоже не удался: поток больше не поднимаем, объявление не висит."""
    monkeypatch.setattr("radio.audio.session.STREAM_RESTART_PAUSE", 0.0)
    player = _FlakyStreamPlayer(failures=99)
    session = AudioSession(player, _Counter(), AnnouncingFlag())

    with caplog.at_level(logging.WARNING):
        session.speak_text(lambda phrase: f"path:{phrase}", _TEXT_TWO, 60, gap_ms=0)

    # Первая фраза: попытка + повтор, дальше поток мёртв - новых не открываем.
    assert len(player.writers) == 2
    assert len(player.attempts) == 2
    assert player.played == []
