"""Тесты озвучки: выбор плеера, команды, таймауты (без аудио и сети)."""

from __future__ import annotations

from pathlib import Path

import pytest

from radio import tts as tts_module
from radio.config import AudioConfig, NetConfig
from radio.tts import TTS, TTSError, build_play_command, resolve_player


class _Clock:
    """Подмена ``tts.time``: детерминированное «сейчас» + запись sleep'ов."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t
        self.slept = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


# --- выбор плеера --------------------------------------------------------

def test_resolve_player_auto_prefers_ffmpeg(monkeypatch) -> None:
    """В режиме auto первым выбирается ffmpeg (pulse-вывод дожимает буфер)."""
    available = {"ffmpeg": "/usr/bin/ffmpeg", "ffplay": "/usr/bin/ffplay"}
    monkeypatch.setattr(tts_module.shutil, "which", lambda name: available.get(name))
    assert resolve_player("auto") == "ffmpeg"


def test_resolve_player_auto_falls_back_to_ffplay(monkeypatch) -> None:
    """Без ffmpeg выбирается ffplay."""
    available = {"ffplay": "/usr/bin/ffplay", "paplay": "/usr/bin/paplay"}
    monkeypatch.setattr(tts_module.shutil, "which", lambda name: available.get(name))
    assert resolve_player("auto") == "ffplay"


def test_resolve_player_auto_falls_back_to_paplay(monkeypatch) -> None:
    """Без ffmpeg/ffplay выбирается paplay."""
    available = {"paplay": "/usr/bin/paplay"}
    monkeypatch.setattr(tts_module.shutil, "which", lambda name: available.get(name))
    assert resolve_player("auto") == "paplay"


def test_resolve_player_none_when_missing(monkeypatch) -> None:
    """Если ни одного плеера нет — None."""
    monkeypatch.setattr(tts_module.shutil, "which", lambda name: None)
    assert resolve_player("auto") is None


def test_resolve_player_explicit_override(monkeypatch) -> None:
    """Явно заданный плеер используется как есть (если доступен)."""
    monkeypatch.setattr(
        tts_module.shutil,
        "which",
        lambda name: "/usr/bin/" + name if name in {"aplay", "ffplay"} else None,
    )
    assert resolve_player("aplay") == "aplay"
    assert resolve_player("ffplay") == "ffplay"  # явный ffplay уважается
    assert resolve_player("mpg123") is None


# --- команды проигрывания ------------------------------------------------

def test_build_play_command_ffmpeg_no_volume() -> None:
    """ffmpeg без громкости: aresample → fade-out (reverse-трюк) → apad.

    Цепочка ``-af``: ``aresample=48000`` (детерминированная длина пада),
    ``areverse,afade=t=in:st=0:d=0.040,areverse`` (затухание в реальном конце —
    убирает щелчок) и ``apad=pad_len=144000`` (3000 мс × 48 кГц — тишина вместо
    срезаемой PA речи). Устройство по умолчанию.
    """
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffmpeg", path)
    assert command == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af",
        "aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,apad=pad_len=144000",
        "-f", "pulse", "default",
    ]


def test_build_play_command_ffmpeg_with_volume() -> None:
    """Громкость 60 → ``volume=0.60,aresample=48000,<fade>,apad=pad_len=144000``."""
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffmpeg", path, volume=60)
    assert command == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af",
        "volume=0.60,aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,apad=pad_len=144000",
        "-f", "pulse", "default",
    ]
    # Кламп 0..100 → 0.00..1.00 (с сохранением fade и пада).
    idx = build_play_command("ffmpeg", path, volume=250).index("-af")
    assert build_play_command("ffmpeg", path, volume=250)[idx + 1] == (
        "volume=1.00,aresample=48000,areverse,afade=t=in:st=0:d=0.040,"
        "areverse,apad=pad_len=144000"
    )
    idx = build_play_command("ffmpeg", path, volume=-5).index("-af")
    assert build_play_command("ffmpeg", path, volume=-5)[idx + 1] == (
        "volume=0.00,aresample=48000,areverse,afade=t=in:st=0:d=0.040,"
        "areverse,apad=pad_len=144000"
    )


def test_build_play_command_ffmpeg_uses_pad_len_not_pad_dur() -> None:
    """Только ``pad_len``: ``pad_dur``/``whole_dur`` на ffmpeg 4.1.6 падают."""
    path = Path("/tmp/a.mp3")
    for command in (
        build_play_command("ffmpeg", path),
        build_play_command("ffmpeg", path, volume=60),
    ):
        joined = " ".join(command)
        assert "apad=pad_len=" in joined
        assert "pad_dur" not in joined
        assert "whole_dur" not in joined
        assert "-t" not in command


def test_build_play_command_ffmpeg_fade_disabled() -> None:
    """``fade_ms=0`` убирает fade (нет ``areverse``), пад остаётся последним."""
    path = Path("/tmp/a.mp3")
    assert build_play_command("ffmpeg", path, fade_ms=0) == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af", "aresample=48000,apad=pad_len=144000",
        "-f", "pulse", "default",
    ]
    with_vol = build_play_command("ffmpeg", path, volume=60, fade_ms=0)
    idx = with_vol.index("-af")
    assert with_vol[idx + 1] == "volume=0.60,aresample=48000,apad=pad_len=144000"
    assert "areverse" not in " ".join(with_vol)
    assert "afade" not in " ".join(with_vol)


def test_build_play_command_ffmpeg_fade_seconds_format() -> None:
    """Длительность fade форматируется в 3 знака (``d=0.040``), кламп >= 0."""
    path = Path("/tmp/a.mp3")
    idx = build_play_command("ffmpeg", path, fade_ms=100).index("-af")
    assert build_play_command("ffmpeg", path, fade_ms=100)[idx + 1] == (
        "aresample=48000,areverse,afade=t=in:st=0:d=0.100,areverse,"
        "apad=pad_len=144000"
    )
    # Отрицательное значение обнуляется → fade выключен.
    assert build_play_command("ffmpeg", path, fade_ms=-50)[idx] == "-af"
    assert build_play_command("ffmpeg", path, fade_ms=-50)[idx + 1] == (
        "aresample=48000,apad=pad_len=144000"
    )


def test_build_play_command_ffmpeg_pad_len_scales_with_pad_ms() -> None:
    """``pad_ms`` задаёт длину пада в сэмплах при 48 кГц (0 → pad_len=0)."""
    path = Path("/tmp/a.mp3")
    idx = build_play_command("ffmpeg", path, pad_ms=0).index("-af")
    assert build_play_command("ffmpeg", path, pad_ms=0)[idx + 1] == (
        "aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,apad=pad_len=0"
    )
    idx = build_play_command("ffmpeg", path, pad_ms=2000).index("-af")
    assert build_play_command("ffmpeg", path, pad_ms=2000)[idx + 1] == (
        "aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,apad=pad_len=96000"
    )


def test_build_play_command_ffmpeg_device() -> None:
    """@DEFAULT_SINK@ и None → default; реальное имя sink — как есть."""
    path = Path("/tmp/a.mp3")
    assert build_play_command("ffmpeg", path, device="@DEFAULT_SINK@")[-1] == "default"
    assert build_play_command("ffmpeg", path, device=None)[-1] == "default"
    real = "alsa_output.platform-soc_sound.stereo-fallback"
    assert build_play_command("ffmpeg", path, device=real)[-1] == real


def test_pulse_device_helper() -> None:
    """Прямая проверка хелпера _pulse_device."""
    from radio.tts import _pulse_device

    assert _pulse_device(None) == "default"
    assert _pulse_device("") == "default"
    assert _pulse_device("@DEFAULT_SINK@") == "default"
    assert _pulse_device("alsa_output.platform-soc_sound.stereo-fallback") == (
        "alsa_output.platform-soc_sound.stereo-fallback"
    )


# --- лимит проигрывания (включает хвостовой пад) -------------------------

def _stub_duration(monkeypatch, value) -> None:
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _path: value)


def test_playback_timeout_includes_pad(monkeypatch) -> None:
    """Известная длительность → duration + margin + pad (пад учтён)."""
    path = Path("/tmp/a.mp3")
    _stub_duration(monkeypatch, 18.0)

    assert tts_module.playback_timeout(path, 30.0) == 18.0 + 5.0 + 3.0
    assert tts_module.playback_timeout(path, 30.0, pad_ms=0) == 18.0 + 5.0 + 0.0
    assert tts_module.playback_timeout(path, 30.0, pad_ms=2000) == 18.0 + 5.0 + 2.0


def test_playback_timeout_never_below_duration_plus_margin(monkeypatch) -> None:
    """Лимит НИКОГДА не меньше duration + margin (пад только увеличивает)."""
    path = Path("/tmp/a.mp3")
    _stub_duration(monkeypatch, 18.0)

    for pad in (None, 0, 3000, 9000):
        assert tts_module.playback_timeout(path, 30.0, pad_ms=pad) >= 18.0 + 5.0


def test_playback_timeout_never_kills_long_phrase(monkeypatch) -> None:
    """Длинная фраза: лимит не урезается ``cap`` (иначе хвост обрезался бы)."""
    path = Path("/tmp/long.mp3")
    _stub_duration(monkeypatch, 120.0)

    timeout = tts_module.playback_timeout(path, 30.0)

    assert timeout >= 120.0 + 5.0          # не меньше duration + margin
    assert timeout == 120.0 + 5.0 + 3.0    # и включает пад


def test_playback_timeout_unknown_duration_returns_cap(monkeypatch) -> None:
    """Неизвестная длительность → щедрый таймаут (cap), не меньше минимума."""
    path = Path("/tmp/unknown.mp3")
    _stub_duration(monkeypatch, None)

    assert tts_module.playback_timeout(path, 30.0) == 30.0
    # Без явного cap берётся щедрый дефолт.
    assert tts_module.playback_timeout(path) == tts_module._PLAY_TIMEOUT_CAP
    assert tts_module._PLAY_TIMEOUT_CAP >= 120.0
    # Совсем маленький/нулевой cap поднимается до минимума.
    assert tts_module.playback_timeout(path, 0) == tts_module._PLAY_TIMEOUT_CAP
    assert tts_module.playback_timeout(path, 1.0) == tts_module._PLAY_TIMEOUT_MIN


def test_build_play_command_ffplay() -> None:
    """Базовый ffplay без громкости (явный плеер — команда прежняя)."""
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffplay", path)
    assert command == ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", str(path)]


def test_build_play_command_ffplay_with_volume() -> None:
    """ffplay с явной громкостью (и клампом 0..100)."""
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffplay", path, volume=80)
    assert command[:5] == ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error"]
    assert "-volume" in command and "80" in command
    assert command[-1] == str(path)
    assert "100" in build_play_command("ffplay", path, volume=250)


def test_build_play_command_paplay_and_aplay() -> None:
    """Команды для paplay и aplay."""
    path = Path("/tmp/a.mp3")
    assert build_play_command("paplay", path) == ["paplay", str(path)]
    assert build_play_command("aplay", path) == ["aplay", "-q", str(path)]


# --- воспроизведение -----------------------------------------------------

def test_play_file_uses_resolved_player_and_timeout(tmp_path, monkeypatch) -> None:
    """play_file запускает выбранный плеер с ограничением времени."""
    media = tmp_path / "jingle.mp3"
    media.write_bytes(b"fake")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 7.5)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs
        return None

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)
    engine = TTS(AudioConfig(), tmp_path)
    engine.play_file(media)

    assert calls["command"][0] == "ffplay"
    assert calls["command"][-1] == str(media)
    assert calls["kwargs"]["timeout"] == 7.5


def test_play_file_passes_sink_to_ffmpeg(tmp_path, monkeypatch) -> None:
    """play_file прокидывает sink конфига в команду ffmpeg (последний аргумент)."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    calls = {}
    monkeypatch.setattr(
        tts_module.subprocess, "run", lambda command, **kw: calls.update(command=command)
    )

    sink = "alsa_output.platform-soc_sound.stereo-fallback"
    engine = TTS(AudioConfig(sink=sink), tmp_path)
    engine.play_file(media)

    assert calls["command"][0] == "ffmpeg"
    assert calls["command"][-1] == sink
    assert calls["command"][-3:-1] == ["-f", "pulse"]


def test_play_file_passes_default_sink_when_at_default(tmp_path, monkeypatch) -> None:
    """Дефолтный ``@DEFAULT_SINK@`` уходит в ffmpeg как ``default``."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    calls = {}
    monkeypatch.setattr(
        tts_module.subprocess, "run", lambda command, **kw: calls.update(command=command)
    )

    engine = TTS(AudioConfig(), tmp_path)  # sink по умолчанию @DEFAULT_SINK@
    engine.play_file(media)

    assert calls["command"][-1] == "default"


def test_play_file_waits_remaining_duration(tmp_path, monkeypatch) -> None:
    """play_file дожидается реального конца аудио (duration + pad − прошедшее)."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5  # плеер вернулся через 0.5 с (аудио 2.0 с + пад 1.5 с)

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media)

    assert clock.slept == [pytest.approx(3.0)]  # 2.0 + 1.5 − 0.5


def test_play_file_no_wait_when_player_outlasts(tmp_path, monkeypatch) -> None:
    """Если плеер работал дольше ``duration + pad`` — не спим."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 4.0  # больше 2.0 + 1.5

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media)

    assert clock.slept == []


def test_play_file_no_wait_when_duration_unknown(tmp_path, monkeypatch) -> None:
    """Неизвестная длительность (нет ffprobe) — не ждём вовсе."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    monkeypatch.setattr(tts_module.subprocess, "run", lambda command, **kw: None)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media)

    assert clock.slept == []


def test_play_file_waits_even_on_error(tmp_path, monkeypatch) -> None:
    """При ошибке плеера всё равно дожидаемся конца (finally) и пробрасываем."""
    import subprocess

    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    with pytest.raises(TTSError):
        engine.play_file(media)

    assert clock.slept == [pytest.approx(3.0)]


def test_play_file_raises_without_player(tmp_path, monkeypatch) -> None:
    """Без доступного плеера поднимается TTSError."""
    media = tmp_path / "beep.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: None)
    engine = TTS(AudioConfig(), tmp_path)
    with pytest.raises(TTSError):
        engine.play_file(media)


def test_play_file_missing_file(tmp_path) -> None:
    """Отсутствующий файл — TTSError."""
    engine = TTS(AudioConfig(), tmp_path)
    with pytest.raises(TTSError):
        engine.play_file(tmp_path / "нет.mp3")


def test_play_file_timeout_raises_tts_error(tmp_path, monkeypatch) -> None:
    """Превышение лимита превращается в TTSError (никогда не висим)."""
    import subprocess

    media = tmp_path / "long.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 1.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1.0)

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)
    engine = TTS(AudioConfig(), tmp_path)
    with pytest.raises(TTSError):
        engine.play_file(media)


# --- громкость объявления ------------------------------------------------

def test_speak_passes_volume_to_play_file(tmp_path, monkeypatch) -> None:
    """``speak(volume=N)`` прокидывает громкость в play_file."""
    media = tmp_path / "tts.mp3"
    media.write_bytes(b"x")
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(engine, "synthesize", lambda text: media)
    seen = {}
    monkeypatch.setattr(
        engine,
        "play_file",
        lambda path, duck=False, volume=None, wait_pad=True: seen.update(
            duck=duck, volume=volume
        ),
    )
    engine.speak("Погода", duck=True, volume=60)
    assert seen == {"duck": True, "volume": 60}


# --- бипы (тот же robust-плеер) ------------------------------------------

def test_play_beep_routes_through_play_file(tmp_path, monkeypatch) -> None:
    """play_beep идёт через play_file, т.е. через robust-плеер (mp3)."""
    beep = tmp_path / "beep.mp3"
    beep.write_bytes(b"x")
    engine = TTS(AudioConfig(beep_file=beep), tmp_path)
    seen = {}
    monkeypatch.setattr(
        engine, "play_file", lambda path, duck=False: seen.update(path=path, duck=duck)
    )
    engine.play_beep()
    assert seen["path"] == beep
    assert seen["duck"] is False


def test_play_beep_noop_without_file(tmp_path) -> None:
    """Нет файла бипа — тихо ничего не делаем."""
    engine = TTS(AudioConfig(beep_file=tmp_path / "нет.mp3"), tmp_path)
    engine.play_beep()


def test_play_beep_duck_passed_through(tmp_path, monkeypatch) -> None:
    """``play_beep(duck=True)`` прокидывает duck в play_file (для живого радио)."""
    beep = tmp_path / "beep.mp3"
    beep.write_bytes(b"x")
    engine = TTS(AudioConfig(beep_file=beep), tmp_path)
    seen = {}
    monkeypatch.setattr(
        engine, "play_file", lambda path, duck=False: seen.update(duck=duck)
    )
    engine.play_beep(duck=True)
    assert seen["duck"] is True


# --- ducking sink-input MPD ----------------------------------------------

_SINK_INPUTS = (
    "Sink Input #5\n"
    "\tDriver: protocol-native.c\n"
    "\tProperties:\n"
    '\t\tapplication.name = "ffplay"\n'
    "\tVolume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB\n"
    "\n"
    "Sink Input #7\n"
    "\tDriver: protocol-native.c\n"
    "\tProperties:\n"
    '\t\tapplication.name = "Music Player Daemon"\n'
    "\tVolume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB\n"
)


class _Proc:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def _called(calls, tail):
    return any(c[-len(tail):] == tail for c in calls)


def _has_token(calls, token):
    return any(token in c for c in calls)


def _fake_pactl(calls, list_text, volume_text="Volume: front-left: 65536 / 80% / 0.00 dB\n"):
    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[-2:] == ["list", "sink-inputs"]:
            return _Proc(list_text)
        if len(cmd) >= 2 and cmd[1] == "get-sink-input-volume":
            return _Proc(volume_text)
        return _Proc("")

    return fake_run


def test_parse_sink_input_index() -> None:
    """Разбор ``pactl list sink-inputs`` по application.name."""
    from radio.tts import parse_sink_input_index

    assert parse_sink_input_index(_SINK_INPUTS, "Music Player Daemon") == 7
    assert parse_sink_input_index(_SINK_INPUTS, "ffplay") == 5
    assert parse_sink_input_index(_SINK_INPUTS, "нет такого") is None


# --- разбор громкости из ``pactl list sink-inputs`` ----------------------

#: Реалистичный вывод (C-локаль): блок MPD первым, постороннее приложение вторым.
_VOLUME_SAMPLE = (
    "Sink Input #7\n"
    "\tDriver: protocol-native.c\n"
    "\tProperties:\n"
    '\t\tapplication.name = "Music Player Daemon"\n'
    "\tVolume: front-left: 32768 / 50% / -6.00 dB,   front-right: 32768 / 50% / -6.00 dB\n"
    "\tMute: no\n"
    "\n"
    "Sink Input #5\n"
    "\tDriver: protocol-native.c\n"
    "\tProperties:\n"
    '\t\tapplication.name = "ffplay"\n'
    "\tVolume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB\n"
)

#: Локализованный заголовок (ru_RU): ``Sink Input #`` не находится — вот почему
#: локаль для pactl форсируется в C.
_LOCALIZED_SAMPLE = (
    "Поток данных #16\n"
    "\tДрайвер: protocol-native.c\n"
    "\tГромкость: front-left: 32768 / 50% / -6.00 dB\n"
)


def test_parse_sink_input_volume() -> None:
    """Громкость каждого блока по индексу; отсутствие/без Volume → None."""
    from radio.tts import parse_sink_input_volume

    assert parse_sink_input_volume(_VOLUME_SAMPLE, 7) == 50
    assert parse_sink_input_volume(_VOLUME_SAMPLE, 5) == 100
    assert parse_sink_input_volume(_VOLUME_SAMPLE, 999) is None
    assert parse_sink_input_volume("", 7) is None
    # Блок есть, но строки громкости в нём нет.
    no_volume = 'Sink Input #7\n\tapplication.name = "Music Player Daemon"\n'
    assert parse_sink_input_volume(no_volume, 7) is None


def test_parse_sink_input_volume_localized_header_is_none() -> None:
    """Локализованный заголовок ``Поток данных #16`` не разбирается → None.

    Документирует необходимость принудительной локали C для pactl.
    """
    from radio.tts import parse_sink_input_volume

    assert parse_sink_input_volume(_LOCALIZED_SAMPLE, 16) is None


def _fake_mixer(list_text: str, fallback_text: str = ""):
    """Фейковый ``_run_mixer``: разные ответы на list и get-sink-input-volume."""

    def run(args, timeout: float = 5.0):
        if args[:2] == ["list", "sink-inputs"]:
            return _Proc(list_text)
        if args and args[0] == "get-sink-input-volume":
            return _Proc(fallback_text)
        return _Proc("")

    return run


def test_get_sink_input_volume_from_list(tmp_path, monkeypatch) -> None:
    """Громкость читается из ``pactl list sink-inputs`` (одна команда, без лишнего RTT)."""
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(engine, "_run_mixer", _fake_mixer(_VOLUME_SAMPLE))

    assert engine.get_sink_input_volume(7) == 50
    assert engine.get_sink_input_volume(5) == 100


def test_get_sink_input_volume_unknown_index_returns_none(tmp_path, monkeypatch) -> None:
    """Нет блока с индексом и пустой резерв → None, без исключения."""
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(engine, "_run_mixer", _fake_mixer(_VOLUME_SAMPLE, ""))

    assert engine.get_sink_input_volume(999) is None


def test_get_sink_input_volume_falls_back_to_command(tmp_path, monkeypatch) -> None:
    """Если разбор списка не дал громкость — резервная команда PA 13+."""
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(
        engine,
        "_run_mixer",
        _fake_mixer("", "Volume: front-left: 65536 / 60% / 0.00 dB\n"),
    )

    assert engine.get_sink_input_volume(7) == 60


def test_get_sink_input_volume_fallback_no_command_returns_none(
    tmp_path, monkeypatch
) -> None:
    """PA 12.2: ``get-sink-input-volume`` печатает ``No valid command specified.`` → None."""
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(
        engine, "_run_mixer", _fake_mixer("", "No valid command specified.\n")
    )

    assert engine.get_sink_input_volume(7) is None


def test_run_mixer_forces_c_locale(tmp_path, monkeypatch) -> None:
    """pactl запускается с форсированной локалью C, даже если среда задала ru_RU.

    ``setdefault`` не помогал: переменные уже есть в окружении.
    """
    engine = TTS(AudioConfig(), tmp_path)
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return _Proc("")

    monkeypatch.setenv("LC_ALL", "ru_RU.UTF-8")
    monkeypatch.setenv("LANG", "ru_RU.UTF-8")
    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)

    engine._run_mixer(["list", "sink-inputs"])

    assert captured["env"]["LC_ALL"] == "C"
    assert captured["env"]["LANG"] == "C"


def test_duck_context_ducks_and_restores(tmp_path, monkeypatch) -> None:
    """Исходная 100 + duck_level 25 → заглушить до 25, затем вернуть 100."""
    engine = TTS(AudioConfig(duck_level=25), tmp_path)
    calls = []
    monkeypatch.setattr(engine, "find_sink_input", lambda: 7)
    monkeypatch.setattr(engine, "get_sink_input_volume", lambda _idx: 100)
    monkeypatch.setattr(
        engine, "set_sink_input_volume", lambda idx, pct: calls.append((idx, pct))
    )

    with engine._ducked():
        assert calls == [(7, 25)]

    assert calls == [(7, 25), (7, 100)]


def test_duck_context_noop_when_volume_unknown(tmp_path, monkeypatch) -> None:
    """Не удалось прочитать громкость → дукинг не включаем и нечего восстанавливать."""
    engine = TTS(AudioConfig(duck_level=25), tmp_path)
    calls = []
    monkeypatch.setattr(engine, "find_sink_input", lambda: 7)
    monkeypatch.setattr(engine, "get_sink_input_volume", lambda _idx: None)
    monkeypatch.setattr(
        engine, "set_sink_input_volume", lambda idx, pct: calls.append((idx, pct))
    )

    with engine._ducked():
        pass

    assert calls == []


def test_duck_targets_mpd_sink_input_and_restores(tmp_path, monkeypatch) -> None:
    """Дукинг глушит sink-ВХОД MPD и возвращает его громкость; global sink не трогаем.

    Исходная громкость читается из ``pactl list sink-inputs`` (блок #7 = 100%).
    """
    calls = []
    monkeypatch.setattr(
        tts_module.subprocess,
        "run",
        _fake_pactl(calls, _SINK_INPUTS),
    )
    engine = TTS(AudioConfig(duck_level=0), tmp_path)

    with engine._ducked():
        pass

    assert _called(calls, ["list", "sink-inputs"])
    assert _called(calls, ["set-sink-input-volume", "7", "0%"])      # заглушили MPD
    assert _called(calls, ["set-sink-input-volume", "7", "100%"])    # вернули исходное
    assert not _has_token(calls, "set-sink-volume")                  # глобальный sink не трогаем


def test_duck_noop_when_mpd_input_absent(tmp_path, monkeypatch) -> None:
    """Нет sink-input MPD (не играет) — тихо ничего не делаем, без ошибок."""
    calls = []
    text = 'Sink Input #5\n\t\tapplication.name = "ffplay"\n'
    monkeypatch.setattr(tts_module.subprocess, "run", _fake_pactl(calls, text))
    engine = TTS(AudioConfig(duck_level=0), tmp_path)

    with engine._ducked():
        pass

    assert not _has_token(calls, "set-sink-input-volume")
    assert not _has_token(calls, "set-sink-volume")


def test_duck_level_configurable(tmp_path, monkeypatch) -> None:
    """``duck_level`` задаёт, до какой громкости глушить MPD."""
    calls = []
    monkeypatch.setattr(
        tts_module.subprocess,
        "run",
        _fake_pactl(calls, _SINK_INPUTS, "Volume: front-left: 65536 / 100% / 0.00 dB\n"),
    )
    engine = TTS(AudioConfig(duck_level=15), tmp_path)

    with engine._ducked():
        pass

    assert _called(calls, ["set-sink-input-volume", "7", "15%"])
    assert _called(calls, ["set-sink-input-volume", "7", "100%"])



# --- синтез --------------------------------------------------------------

def test_synthesize_retries_and_keeps_no_partial_cache(tmp_path, monkeypatch) -> None:
    """Сбой синтеза повторяется, но частичный файл в кеш не попадает."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig(attempts=2, backoff=1.0, timeout=5.0))
    attempts = {"n": 0}

    def fake_attempt(text, lang, tmp_path_):
        attempts["n"] += 1
        raise TTSError("сеть недоступна")

    monkeypatch.setattr(engine, "_synthesize_attempt", fake_attempt)
    monkeypatch.setattr(tts_module.netutil.time, "sleep", lambda _s: None)

    with pytest.raises(TTSError):
        engine.synthesize("Привет")

    assert attempts["n"] == 2
    assert list(tmp_path.glob("*.mp3")) == []
    assert list(tmp_path.glob("*.part")) == []


def test_text_hash_stable() -> None:
    """Хеш стабилен и учитывает язык."""
    from radio.tts import cache_filename, text_hash

    assert text_hash("привет") == text_hash("привет")
    assert text_hash("привет") != text_hash("пока")
    assert cache_filename("привет").endswith(".mp3")


# --- библиотека сэмплов: короткие фразы кешируются -----------------------

def _stub_synth(engine, monkeypatch):
    """Подменяет сетевой синтез: считает вызовы, пишет байты в целевой файл."""
    calls = {"n": 0}

    def fake_attempt(text, lang, tmp_path_):
        calls["n"] += 1
        tmp_path_.write_bytes(b"fake-audio")

    monkeypatch.setattr(engine, "_synthesize_attempt", fake_attempt)
    return calls


def test_short_phrase_is_cached_and_reused(tmp_path, monkeypatch) -> None:
    """Короткая фраза кладётся в библиотеку сэмплов и переиспользуется без gTTS."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    calls = _stub_synth(engine, monkeypatch)

    first = engine.synthesize("Погода")  # 6 символов < 40
    assert first.is_file()
    assert first == engine.cache_path("Погода")  # кеш-путь в библиотеке
    assert calls["n"] == 1

    second = engine.synthesize("Погода")
    assert second == first
    assert calls["n"] == 1  # из библиотеки, gTTS повторно НЕ вызывался


def test_short_phrase_cache_lookup_skips_synthesis(tmp_path, monkeypatch) -> None:
    """Если сэмпл уже в библиотеке — синтез (сеть) не запускается вовсе."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    cached = engine.cache_path("Погода")
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"already-here")

    def boom(*args, **kwargs):
        raise AssertionError("gTTS не должен вызываться при попадании в кеш")

    monkeypatch.setattr(engine, "_synthesize_attempt", boom)
    assert engine.synthesize("Погода") == cached


def test_long_phrase_is_not_cached(tmp_path, monkeypatch) -> None:
    """Длинная фраза (>=40) НЕ кладётся в библиотеку и синтезируется каждый раз."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    calls = _stub_synth(engine, monkeypatch)
    long_text = "П" * 40  # ровно 40 символов

    first = engine.synthesize(long_text)
    assert first.is_file()
    assert list(tmp_path.glob("*.mp3")) == []  # в библиотеке сэмплов пусто

    second = engine.synthesize(long_text)
    assert calls["n"] == 2  # повторный синтез, из кеша не берём
    assert second != engine.cache_path(long_text)

    # Временный файл длинной фразы удаляется после проигрывания.
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 3.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)
    monkeypatch.setattr(tts_module.subprocess, "run", lambda *a, **k: None)
    engine.play_file(second)
    assert not second.exists()


def test_should_cache_threshold() -> None:
    """Порог кеширования: <40 кешируем, >=40 нет."""
    from radio.tts import SHORT_PHRASE_MAX_LEN, should_cache

    assert SHORT_PHRASE_MAX_LEN == 40
    assert should_cache("нет")
    assert not should_cache("a" * 40)
    assert not should_cache("a" * 41)
    assert not should_cache("")


# --- config: play_pad_ms --------------------------------------------------

def test_config_play_pad_ms_default(tmp_path) -> None:
    """По умолчанию хвостовой пад 3000 мс (144000 сэмплов при 48 кГц)."""
    from radio.config import load_config

    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.play_pad_ms == 3000


def test_play_pad_seconds_default_and_override() -> None:
    """``_play_pad_seconds(None)`` → 3000 мс; явное значение/кламп уважаются."""
    from radio.tts import _play_pad_seconds

    assert _play_pad_seconds(None) == 3.0
    assert _play_pad_seconds(2000) == 2.0
    assert _play_pad_seconds(0) == 0.0
    assert _play_pad_seconds(-100) == 0.0


def test_config_play_pad_ms_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_AUDIO_PLAY_PAD_MS переопределяет пад."""
    from radio.config import load_config

    monkeypatch.setenv("RADIO_AUDIO_PLAY_PAD_MS", "2500")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.play_pad_ms == 2500


# --- config: play_fade_ms -------------------------------------------------

def test_config_play_fade_ms_default(tmp_path) -> None:
    """По умолчанию затухание в конце 40 мс."""
    from radio.config import load_config

    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.play_fade_ms == 40


def test_config_play_fade_ms_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_AUDIO_PLAY_FADE_MS переопределяет затухание."""
    from radio.config import load_config

    monkeypatch.setenv("RADIO_AUDIO_PLAY_FADE_MS", "80")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.play_fade_ms == 80


def test_play_fade_seconds_default_and_guard() -> None:
    """``_play_fade_seconds(None)`` → 40 мс; отрицательные обнуляются."""
    from radio.tts import _play_fade_seconds

    assert _play_fade_seconds(None) == 0.040
    assert _play_fade_seconds(100) == 0.100
    assert _play_fade_seconds(0) == 0.0
    assert _play_fade_seconds(-50) == 0.0


# --- wait_pad / pad_ms (приветствие без 3-с пауз между частями) ----------

def test_play_file_wait_pad_false_waits_only_duration(tmp_path, monkeypatch) -> None:
    """``wait_pad=False``: пад остаётся в потоке, но ждём только duration."""
    media = tmp_path / "jingle.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5

    monkeypatch.setattr(tts_module.subprocess, "run", fake_run)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media, wait_pad=False)

    assert clock.slept == [pytest.approx(1.5)]  # 2.0 − 0.5, БЕЗ пада 1.5


def test_play_file_wait_pad_default_keeps_full_wait(tmp_path, monkeypatch) -> None:
    """По умолчанию (``wait_pad=True``) ждём ``duration + pad`` как раньше."""
    media = tmp_path / "jingle.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(
        tts_module.subprocess, "run", lambda command, **kw: setattr(clock, "t", clock.t + 0.5)
    )

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media)

    assert clock.slept == [pytest.approx(3.0)]  # 2.0 + 1.5 − 0.5


def test_play_file_pad_ms_override_reaches_command(tmp_path, monkeypatch) -> None:
    """``pad_ms=0`` → ``apad=pad_len=0`` в ``-af`` (пад можно выключить точечно)."""
    media = tmp_path / "probe.wav"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    calls = {}
    monkeypatch.setattr(
        tts_module.subprocess, "run", lambda command, **kw: calls.update(command=command)
    )

    engine = TTS(AudioConfig(play_pad_ms=3000), tmp_path)
    engine.play_file(media, volume=0, pad_ms=0, wait_pad=False)

    command = calls["command"]
    filters = command[command.index("-af") + 1].split(",")
    assert "volume=0.00" in filters
    assert filters[-1] == "apad=pad_len=0"


def test_speak_forwards_wait_pad(tmp_path, monkeypatch) -> None:
    """``speak(wait_pad=False)`` прокидывается в ``play_file``."""
    engine = TTS(AudioConfig(), tmp_path)
    seen = {}
    monkeypatch.setattr(engine, "synthesize", lambda text: tmp_path / "v.mp3")
    monkeypatch.setattr(
        engine,
        "play_file",
        lambda path, duck=False, volume=None, wait_pad=True, pad_ms=None: seen.update(
            duck=duck, volume=volume, wait_pad=wait_pad
        ),
    )

    engine.speak("привет", duck=False, volume=50, wait_pad=False)

    assert seen == {"duck": False, "volume": 50, "wait_pad": False}


