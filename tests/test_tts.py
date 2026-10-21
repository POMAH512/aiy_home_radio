"""Тесты озвучки: выбор плеера, команды, таймауты (без аудио и сети)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from radio import tts as tts_module
from radio.config import AudioConfig, NetConfig
from radio.tts import (
    SPEECH_NETWORK_BACKOFF,
    TTS,
    TTSError,
    build_play_command,
    resolve_player,
)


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


class _FakeStream:
    """Заглушка stdout/stderr PIPE: ``close``/``read`` без реального I/O."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def read(self):
        return ""


class _FakePopen:
    """Заглушка Popen: даёт pid и имитирует работу плеера в wait/communicate."""

    def __init__(self, command, runner, *, pid=4242, **kwargs) -> None:
        self.command = command
        self.pid = pid
        self.runner = runner
        self.kwargs = kwargs
        self.returncode = None
        self.killed = False
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self.stdin = kwargs.get("stdin")

    def _finish(self, timeout=None):
        if self.returncode is None:
            self.runner(self.command, timeout=timeout, **self.kwargs)
            self.returncode = 0

    def communicate(self, timeout=None):
        self._finish(timeout)
        return "", ""

    def wait(self, timeout=None):
        self._finish(timeout)
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _patch_player(monkeypatch, runner, pid: int = 4242) -> None:
    """Подменяет Popen так, чтобы ``runner(command, **kwargs)`` играл роль плеера."""
    def factory(command, **kwargs):
        return _FakePopen(command, runner, pid=pid, **kwargs)

    monkeypatch.setattr(tts_module.subprocess, "Popen", factory)


def _commands(monkeypatch) -> list:
    """Запускает fake-Popen и возвращает список ВСЕХ запущенных команд."""
    seen = []
    _patch_player(monkeypatch, lambda command, **kw: seen.append(command))
    return seen


# --- VLC-движок: по умолчанию считаем недоступным -------------------------

class _UnavailableVlc:
    """Заглушка VLC-плеера: недоступен (тесты идут прежним ffmpeg-путём)."""

    def __init__(self, *args, **kwargs) -> None:
        self.error = "нет libvlc"

    def available(self) -> bool:
        return False

    def play(self, *args, **kwargs) -> bool:
        return False

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_real_vlc(monkeypatch):
    """Тесты не зависят от того, установлен ли python-vlc на машине."""
    monkeypatch.setattr(tts_module, "VlcSamplePlayer", _UnavailableVlc)


class _FakeVlc:
    """Фейковый VLC-плеер: пишет вызовы и возвращает заданный результат."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls = []
        self.error = None

    def available(self) -> bool:
        return True

    def play(self, path, volume=None, timeout=10.0) -> bool:
        self.calls.append((Path(path), volume, timeout))
        return self.ok

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass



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
    """ffmpeg без громкости: aresample → реверс-fade → apad.

    Цепочка ``-af``: ``aresample=48000`` (детерминированная длина пада),
    ``areverse,afade=t=in:st=0:d=0.040,areverse`` (короткий хвост гасится без
    опоры на длительность), ``apad=pad_len=57600`` (страховка от обрезки).
    Вывод — сырой PCM в stdout (``-``), а не ``-f pulse``: его читает pacat.
    """
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffmpeg", path)
    assert command == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af",
        "aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,"
        "apad=pad_len=57600",
        "-f", "s16le", "-ac", "2", "-ar", "48000", "-",
    ]


def test_build_play_command_ffmpeg_with_volume() -> None:
    """Громкость 60 → volume → aresample → реверс-fade → apad."""
    path = Path("/tmp/a.mp3")
    command = build_play_command("ffmpeg", path, volume=60)
    assert command == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af",
        "volume=0.60,aresample=48000,areverse,afade=t=in:st=0:d=0.040,"
        "areverse,apad=pad_len=57600",
        "-f", "s16le", "-ac", "2", "-ar", "48000", "-",
    ]
    # Кламп 0..100 → 0.00..1.00 (с сохранением пада).
    idx = build_play_command("ffmpeg", path, volume=250).index("-af")
    assert build_play_command("ffmpeg", path, volume=250)[idx + 1] == (
        "volume=1.00,aresample=48000,areverse,afade=t=in:st=0:d=0.040,"
        "areverse,apad=pad_len=57600"
    )
    idx = build_play_command("ffmpeg", path, volume=-5).index("-af")
    assert build_play_command("ffmpeg", path, volume=-5)[idx + 1] == (
        "volume=0.00,aresample=48000,areverse,afade=t=in:st=0:d=0.040,"
        "areverse,apad=pad_len=57600"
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
    """``fade_ms=0`` убирает fade, пад остаётся последним."""
    path = Path("/tmp/a.mp3")
    assert build_play_command("ffmpeg", path, fade_ms=0, duration=5.0) == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(path), "-af", "aresample=48000,apad=pad_len=57600",
        "-f", "s16le", "-ac", "2", "-ar", "48000", "-",
    ]
    with_vol = build_play_command("ffmpeg", path, volume=60, fade_ms=0, duration=5.0)
    idx = with_vol.index("-af")
    assert with_vol[idx + 1] == "volume=0.60,aresample=48000,apad=pad_len=57600"
    assert "areverse" not in " ".join(with_vol)
    assert "afade" not in " ".join(with_vol)


def test_build_play_command_ffmpeg_fade_long_by_duration() -> None:
    """Длинный файл (>3 с): ровно один ``afade=t=out:st=duration−fade``, без реверса."""
    path = Path("/tmp/a.mp3")
    idx = build_play_command("ffmpeg", path, fade_ms=40, duration=30.0).index("-af")
    chain = build_play_command("ffmpeg", path, fade_ms=40, duration=30.0)[idx + 1]
    assert chain == (
        "aresample=48000,afade=t=out:st=29.960:d=0.040,apad=pad_len=57600"
    )
    assert chain.count("afade=t=out") == 1
    assert "areverse" not in chain


def test_build_play_command_ffmpeg_fade_short_uses_reverse() -> None:
    """Короткий файл / неизвестная длительность: хвост гасится реверсом.

    У mp3 заголовок может врать (r2d2.mp3: заявлено 1.2016 с, реально 0.993 с),
    поэтому ``st=duration-fade`` для коротких сэмплов не используется.
    """
    path = Path("/tmp/r2d2.mp3")
    for duration in (1.2, 0.05, None):
        command = build_play_command(
            "ffmpeg", path, fade_ms=40, duration=duration
        )
        chain = command[command.index("-af") + 1]
        assert chain == (
            "aresample=48000,areverse,afade=t=in:st=0:d=0.040,areverse,"
            "apad=pad_len=57600"
        ), duration
        assert chain.count("areverse") == 2
        assert "afade=t=out:st" not in chain


def test_build_play_command_has_no_areverse_for_long() -> None:
    """Для длинных файлов ``areverse`` не добавляется (нет лишнего декодирования)."""
    path = Path("/tmp/a.mp3")
    for duration in (3.1, 30.0, 180.0):
        command = build_play_command(
            "ffmpeg", path, volume=60, fade_ms=40, duration=duration
        )
        assert "areverse" not in " ".join(command)


def test_build_play_command_start_delay() -> None:
    """``adelay=150|150`` в начале цепочки; при 0/None задержки нет."""
    path = Path("/tmp/a.mp3")

    def chain(**kwargs):
        command = build_play_command("ffmpeg", path, **kwargs)
        return command[command.index("-af") + 1].split(",")

    assert chain(start_delay_ms=150) == [
        "aresample=48000", "adelay=150|150", "areverse",
        "afade=t=in:st=0:d=0.040", "areverse", "apad=pad_len=57600",
    ]
    assert chain(start_delay_ms=150, volume=60, duration=30.0) == [
        "volume=0.60", "aresample=48000", "adelay=150|150",
        "afade=t=out:st=29.960:d=0.040", "apad=pad_len=57600",
    ]
    assert chain(start_delay_ms=0, fade_ms=0) == [
        "aresample=48000", "apad=pad_len=57600",
    ]
    assert chain(start_delay_ms=None, fade_ms=0) == [
        "aresample=48000", "apad=pad_len=57600",
    ]
    # Отрицательное значение не даёт adelay.
    assert chain(start_delay_ms=-40, fade_ms=0) == [
        "aresample=48000", "apad=pad_len=57600",
    ]


def test_build_play_command_ffmpeg_pad_len_scales_with_pad_ms() -> None:
    """``pad_ms`` задаёт длину пада в сэмплах при 48 кГц (0 → pad_len=0)."""
    path = Path("/tmp/a.mp3")
    idx = build_play_command("ffmpeg", path, pad_ms=0, fade_ms=0).index("-af")
    assert build_play_command("ffmpeg", path, pad_ms=0, fade_ms=0)[idx + 1] == (
        "aresample=48000,apad=pad_len=0"
    )
    idx = build_play_command("ffmpeg", path, pad_ms=2000, fade_ms=0).index("-af")
    assert build_play_command("ffmpeg", path, pad_ms=2000, fade_ms=0)[idx + 1] == (
        "aresample=48000,apad=pad_len=96000"
    )


def test_build_play_command_ffmpeg_writes_pcm_to_stdout() -> None:
    """ffmpeg-путь не использует muxer ``-f pulse``: только сырой PCM в stdout."""
    path = Path("/tmp/a.mp3")
    for command in (
        build_play_command("ffmpeg", path, device="@DEFAULT_SINK@"),
        build_play_command("ffmpeg", path, device=None),
        build_play_command(
            "ffmpeg", path, device="alsa_output.platform-soc_sound.stereo-fallback"
        ),
    ):
        assert command[-1] == "-"
        assert command[-7:-1] == ["-f", "s16le", "-ac", "2", "-ar", "48000"]
        assert "pulse" not in command


def test_build_pacat_command_latency() -> None:
    """``pacat`` читает сырой PCM; ``--latency-msec`` только при N > 0."""
    from radio.tts import build_pacat_command

    base = [
        "pacat", "--playback", "--raw", "--format=s16le",
        "--rate=48000", "--channels=2",
    ]
    assert build_pacat_command(None) == base
    assert build_pacat_command(0) == base
    assert build_pacat_command(-5) == base
    assert build_pacat_command(500) == base + ["--latency-msec", "500"]


def test_build_sample_pipeline_pairs_ffmpeg_with_pacat() -> None:
    """Пара команд: ffmpeg в stdout, pacat с латентностью из аргумента."""
    from radio.tts import build_sample_pipeline

    path = Path("/tmp/a.mp3")
    ffmpeg_command, pacat_command = build_sample_pipeline(path, latency_ms=300)
    assert ffmpeg_command[0] == "ffmpeg"
    assert ffmpeg_command[-1] == "-"
    assert pacat_command[0] == "pacat"
    assert pacat_command[-2:] == ["--latency-msec", "300"]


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

    assert tts_module.playback_timeout(path, 30.0) == 18.0 + 5.0 + 1.2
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
    assert timeout == 120.0 + 5.0 + 1.2    # и включает пад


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

def test_play_file_uses_vlc_when_configured(tmp_path, monkeypatch) -> None:
    """``sample_player=vlc``: играет VLC, ffmpeg-команда не собирается."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    fake = _FakeVlc(ok=True)
    monkeypatch.setattr(tts_module, "VlcSamplePlayer", lambda: fake)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    def boom(*args, **kwargs):
        raise AssertionError("ffmpeg-путь не должен вызываться при VLC")

    monkeypatch.setattr(tts_module, "build_play_command", boom)
    monkeypatch.setattr(tts_module, "resolve_player", boom)
    monkeypatch.setattr(tts_module.subprocess, "Popen", boom)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    engine = TTS(AudioConfig(sample_player="vlc", sample_tail_ms=250), tmp_path)
    engine.play_file(media, volume=40)

    assert fake.calls == [(media, 40, pytest.approx(7.0))]  # duration + 5 с
    assert clock.slept == [pytest.approx(0.25)]  # sample_tail_ms


def test_play_file_uses_ffmpeg_when_configured(tmp_path, monkeypatch) -> None:
    """``sample_player=ffmpeg``: VLC не создаётся, строится ffmpeg|pacat."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    created = []

    class _SpyVlc(_FakeVlc):
        def __init__(self) -> None:
            created.append(self)
            super().__init__()

    monkeypatch.setattr(tts_module, "VlcSamplePlayer", _SpyVlc)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(AudioConfig(sample_player="ffmpeg"), tmp_path)
    engine.play_file(media)

    assert created == []  # VLC-плеер не создавался
    assert [command[0] for command in seen] == ["ffmpeg", "pacat"]
    assert seen[0][-1] == "-"


def test_play_file_ffmpeg_pipeline_latency_from_config(tmp_path, monkeypatch) -> None:
    """``audio.sample_latency_ms`` попадает в ``pacat --latency-msec``."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(
        AudioConfig(sample_player="ffmpeg", sample_latency_ms=350), tmp_path
    )
    engine.play_file(media)

    pacat_command = seen[1]
    assert pacat_command[0] == "pacat"
    assert pacat_command[-2:] == ["--latency-msec", "350"]


def test_play_file_ffmpeg_probes_duration_once(tmp_path, monkeypatch) -> None:
    """ffmpeg|pacat: ffprobe вызывается ОДИН раз (лимит считается по duration)."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    probes = []
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(
        tts_module,
        "_ffprobe_duration",
        lambda p: probes.append(p) or 3.0,
    )
    _commands(monkeypatch)

    engine = TTS(AudioConfig(sample_player="ffmpeg"), tmp_path)
    engine.play_file(media)

    assert len(probes) == 1


def test_play_file_ffmpeg_pipeline_without_latency(tmp_path, monkeypatch) -> None:
    """``sample_latency_ms=0`` — ``--latency-msec`` не передаётся."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(
        AudioConfig(sample_player="ffmpeg", sample_latency_ms=0), tmp_path
    )
    engine.play_file(media)

    assert "--latency-msec" not in seen[1]


def test_play_file_falls_back_when_vlc_unavailable(tmp_path, monkeypatch) -> None:
    """VLC выбран, но недоступен (нет libvlc) — работает ffmpeg с падом."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(AudioConfig(sample_player="vlc"), tmp_path)
    assert engine._vlc is None

    engine.play_file(media)

    ffmpeg_command = next(c for c in seen if c[0] == "ffmpeg")
    filters = ffmpeg_command[ffmpeg_command.index("-af") + 1]
    assert "apad=pad_len=" in filters


def test_vlc_ducking_removed_only_after_tail(tmp_path, monkeypatch) -> None:
    """Ducking снимается после возврата VLC и хвостовой тишины, не раньше."""
    import contextlib

    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    events = []
    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    class _EventVlc(_FakeVlc):
        def play(self, path, volume=None, timeout=10.0) -> bool:
            events.append("play")
            return True

    monkeypatch.setattr(tts_module, "VlcSamplePlayer", _EventVlc)

    engine = TTS(AudioConfig(sample_player="vlc", sample_tail_ms=250), tmp_path)
    monkeypatch.setattr(
        clock,
        "sleep",
        lambda seconds: (events.append("sleep"), setattr(clock, "t", clock.t + seconds)),
    )

    @contextlib.contextmanager
    def fake_ducked():
        events.append("duck")
        try:
            yield
        finally:
            events.append("unduck")

    monkeypatch.setattr(engine, "_ducked", fake_ducked)
    engine.play_file(media, duck=True)

    assert events == ["duck", "play", "sleep", "unduck"]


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

    _patch_player(monkeypatch, fake_run)
    engine = TTS(AudioConfig(), tmp_path)
    engine.play_file(media)

    assert calls["command"][0] == "ffplay"
    assert calls["command"][-1] == str(media)
    assert calls["kwargs"]["timeout"] == 7.5


def test_pipeline_connects_ffmpeg_stdout_to_pacat_stdin(tmp_path, monkeypatch) -> None:
    """PIPE ffmpeg.stdout → pacat.stdin закрывается в родителе, оба дожидаются."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _path, _cap, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    procs = []

    def factory(command, **kwargs):
        process = _FakePopen(
            command, lambda *a, **k: None, pid=5000 + len(procs), **kwargs
        )
        procs.append(process)
        return process

    monkeypatch.setattr(tts_module.subprocess, "Popen", factory)

    engine = TTS(AudioConfig(sample_player="ffmpeg"), tmp_path)
    engine.play_file(media)

    assert [p.command[0] for p in procs] == ["ffmpeg", "pacat"]
    assert procs[1].stdin is procs[0].stdout
    assert procs[0].stdout.closed
    assert all(p.returncode == 0 for p in procs)  # оба дождались (нет зомби)


def test_play_file_waits_sample_tail_after_pipeline(tmp_path, monkeypatch) -> None:
    """ffmpeg|pacat: после завершения обоих процессов ждём ``sample_tail_ms``."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5  # каждый из двух процессов «работает» 0.5 с

    _patch_player(monkeypatch, fake_run)

    engine = TTS(AudioConfig(sample_tail_ms=250), tmp_path)
    engine.play_file(media)

    assert clock.slept == [pytest.approx(0.25)]  # sample_tail_ms


def test_play_file_no_tail_when_disabled(tmp_path, monkeypatch) -> None:
    """``sample_tail_ms=0`` — после пайплайна не спим."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 4.0

    _patch_player(monkeypatch, fake_run)

    engine = TTS(AudioConfig(sample_tail_ms=0), tmp_path)
    engine.play_file(media)

    assert clock.slept == []


def test_play_file_no_wait_when_duration_unknown(tmp_path, monkeypatch) -> None:
    """Неизвестная длительность (нет ffprobe) — старый путь не ждёт вовсе."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    _patch_player(monkeypatch, lambda command, **kw: None)

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    engine.play_file(media)

    assert clock.slept == []


def test_play_file_waits_even_on_error(tmp_path, monkeypatch) -> None:
    """При ошибке плеера всё равно дожидаемся конца (finally) и пробрасываем."""
    import subprocess

    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5
        raise subprocess.CalledProcessError(1, command)

    _patch_player(monkeypatch, fake_run)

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

    _patch_player(monkeypatch, fake_run)
    engine = TTS(AudioConfig(), tmp_path)
    with pytest.raises(TTSError):
        engine.play_file(media)


# --- громкость объявления ------------------------------------------------

def test_play_file_waits_pad_after_successful_drain(
    tmp_path, monkeypatch, caplog
) -> None:
    """После успешного дренажа пад всё равно добирается: итог duration + pad."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    clock = _Clock(1000.0)
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda *a, **k: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)
    _patch_player(
        monkeypatch, lambda command, **kw: setattr(clock, "t", clock.t + 2.0)
    )

    engine = TTS(AudioConfig(play_pad_ms=1500), tmp_path)
    monkeypatch.setattr(engine, "_pulse_sink_input_id", lambda _pid: 7)
    present = iter([True, False])
    monkeypatch.setattr(engine, "_sink_input_present", lambda _i: next(present))

    with caplog.at_level(logging.DEBUG):
        engine.play_file(media)

    elapsed = clock.t - 1000.0
    # 2.0 с плеер + 0.05 с опрос дренажа + 1.45 с пада = 3.5 с.
    assert elapsed == pytest.approx(2.0 + 0.05 + 1.45)
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "TTS: дренаж PA" in messages
    assert "TTS: пад" in messages


def test_play_file_pad_is_lower_bound_even_when_drain_fast(
    tmp_path, monkeypatch
) -> None:
    """Быстрый дренаж не отменяет пад: спим до ``duration + pad`` от старта."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    clock = _Clock(1000.0)
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda *a, **k: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 3.0)
    _patch_player(
        monkeypatch, lambda command, **kw: setattr(clock, "t", clock.t + 3.0)
    )

    engine = TTS(AudioConfig(play_pad_ms=1200), tmp_path)
    monkeypatch.setattr(engine, "_pulse_sink_input_id", lambda _pid: 7)
    monkeypatch.setattr(engine, "_sink_input_present", lambda _i: False)

    engine.play_file(media)

    # 3.0 с аудио + 1.2 с пада − 3.0 с плеера = 1.2 с сна.
    assert clock.slept == [pytest.approx(1.2)]


def test_play_file_falls_back_to_pad_without_sink(tmp_path, monkeypatch) -> None:
    """pactl недоступен/пусто — прежний пад, без падения."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    clock = _Clock(1000.0)
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda *a, **k: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)
    _patch_player(
        monkeypatch, lambda command, **kw: setattr(clock, "t", clock.t + 0.5)
    )

    engine = TTS(AudioConfig(play_pad_ms=300), tmp_path)
    monkeypatch.setattr(engine, "_pulse_sink_input_id", lambda _pid: None)

    engine.play_file(media)  # не бросает

    # 2.0 + 0.3 − 0.5 = 1.8 с фолбэка на пад
    assert clock.slept == [pytest.approx(1.8)]


def test_play_file_pa_drain_has_upper_bound(tmp_path, monkeypatch) -> None:
    """Sink-input не исчезает — ждём не дольше min(3 с, duration+1 с)."""
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    clock = _Clock(1000.0)
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "paplay")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda *a, **k: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)
    _patch_player(
        monkeypatch, lambda command, **kw: setattr(clock, "t", clock.t + 0.5)
    )

    engine = TTS(AudioConfig(play_pad_ms=300), tmp_path)
    monkeypatch.setattr(engine, "_pulse_sink_input_id", lambda _pid: 7)
    monkeypatch.setattr(engine, "_sink_input_present", lambda _i: True)

    engine.play_file(media)

    elapsed = clock.t - 1000.0
    assert 3.4 <= elapsed <= 3.65  # 0.5 с плеер + предел дренажа 3.0 с


def test_speak_passes_volume_to_play_file(tmp_path, monkeypatch) -> None:
    """``speak(volume=N)`` прокидывает громкость в play_file; duck — один раз."""
    media = tmp_path / "tts.mp3"
    media.write_bytes(b"x")
    engine = TTS(AudioConfig(), tmp_path)
    monkeypatch.setattr(engine, "synthesize", lambda text: media)
    seen = {}
    ducked = {"count": 0}

    class _Duck:
        def __enter__(self):
            ducked["count"] += 1
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(engine, "_ducked", lambda: _Duck())
    monkeypatch.setattr(
        engine,
        "play_file",
        lambda path, duck=False, volume=None, wait_pad=True: seen.update(
            duck=duck, volume=volume
        ),
    )
    engine.speak("Погода", duck=True, volume=60)
    assert seen == {"duck": False, "volume": 60}  # duck открыт снаружи, один раз
    assert ducked["count"] == 1


def test_speak_uses_sequence_and_ducks_once(tmp_path, monkeypatch) -> None:
    """Длинный текст: несколько play_file подряд, ducking — один на всё."""
    engine = TTS(AudioConfig(), tmp_path)
    phrases = ["Первая длинная фраза целиком.", "Вторая длинная фраза целиком."]
    monkeypatch.setattr(
        tts_module, "split_sentences", lambda text, limit=200: list(phrases)
    )
    monkeypatch.setattr(engine, "synthesize", lambda text: tmp_path / f"{text}.mp3")
    played = []
    ducked = {"count": 0}

    class _Duck:
        def __enter__(self):
            ducked["count"] += 1
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(engine, "_ducked", lambda: _Duck())
    monkeypatch.setattr(
        engine,
        "play_file",
        lambda path, duck=False, volume=None, wait_pad=True: played.append(
            (str(path), duck)
        ),
    )
    sleeps = []
    real_run = tts_module.run_sequence
    monkeypatch.setattr(
        tts_module,
        "run_sequence",
        lambda phrases, synth, play, **kwargs: real_run(
            phrases, synth, play, sleep=sleeps.append, **kwargs
        ),
    )

    engine.speak("Длинный текст.", volume=40)

    assert played == [
        (str(tmp_path / f"{phrases[0]}.mp3"), False),
        (str(tmp_path / f"{phrases[1]}.mp3"), False),
    ]
    assert ducked["count"] == 1
    assert sleeps == [pytest.approx(0.0)]  # gap только между фразами


# --- бипы вынесены в audio.beep (BeepService) -----------------------------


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
    monkeypatch.setattr(engine._mixer_port, "find_sink_input", lambda: 7)
    monkeypatch.setattr(engine._mixer_port, "get_volume", lambda _idx: 100)
    monkeypatch.setattr(
        engine._mixer_port,
        "set_volume",
        lambda idx, pct: calls.append((idx, pct)),
    )

    with engine._ducked():
        assert calls == [(7, 25)]

    assert calls == [(7, 25), (7, 100)]


def test_duck_context_noop_when_volume_unknown(tmp_path, monkeypatch) -> None:
    """Не удалось прочитать громкость → дукинг не включаем и нечего восстанавливать."""
    engine = TTS(AudioConfig(duck_level=25), tmp_path)
    calls = []
    monkeypatch.setattr(engine._mixer_port, "find_sink_input", lambda: 7)
    monkeypatch.setattr(engine._mixer_port, "get_volume", lambda _idx: None)
    monkeypatch.setattr(
        engine._mixer_port,
        "set_volume",
        lambda idx, pct: calls.append((idx, pct)),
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
    engine = TTS(AudioConfig(speech_attempts=2), tmp_path, NetConfig(backoff=1.0))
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


def test_long_phrase_within_limit_is_cached(tmp_path, monkeypatch) -> None:
    """Фраза длиннее 40, но ≤500 символов кешируется и переиспользуется."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    calls = _stub_synth(engine, monkeypatch)
    long_text = "П" * 40

    first = engine.synthesize(long_text)
    assert first.is_file()
    assert first == engine.cache_path(long_text)  # лежит в библиотеке сэмплов
    assert calls["n"] == 1

    second = engine.synthesize(long_text)
    assert second == first
    assert calls["n"] == 1  # из кеша, gTTS повторно НЕ вызывался


def test_phrase_longer_than_cache_limit_is_transient(tmp_path, monkeypatch) -> None:
    """Фраза длиннее 500 символов НЕ кешируется: временный файл после игры."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    calls = _stub_synth(engine, monkeypatch)
    long_text = "П" * (tts_module.CACHE_MAX_LEN + 1)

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
    _patch_player(monkeypatch, lambda *a, **k: None)
    engine.play_file(second)
    assert not second.exists()


def test_trim_cache_keeps_newest_by_mtime(tmp_path) -> None:
    """Ручная подрезка кеша: остаются ``cap`` самых новых файлов по mtime."""
    engine = TTS(AudioConfig(), tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths = []
    for index in range(3):
        path = tmp_path / f"{index}.mp3"
        path.write_bytes(b"x")
        os.utime(path, (1000.0 + index, 1000.0 + index))
        paths.append(path)

    removed = engine.trim_cache(cap=2)

    assert removed == 1
    assert not paths[0].exists()  # самый старый удалён
    assert paths[1].exists() and paths[2].exists()


def test_trim_cache_removes_stale_part_files(tmp_path) -> None:
    """``trim_cache`` подчищает брошенные ``.part`` (в т.ч. ``.mp3.part``)."""
    engine = TTS(AudioConfig(), tmp_path)
    part = tmp_path / "abc.mp3.part"
    part.write_bytes(b"half")

    engine.trim_cache()

    assert not part.exists()


def test_should_cache_threshold() -> None:
    """Кешируем любую непустую фразу до ``CACHE_MAX_LEN``; пустую — нет."""
    from radio.tts import CACHE_MAX_LEN, should_cache

    assert CACHE_MAX_LEN == 500
    assert should_cache("нет")
    assert should_cache("a" * 40)
    assert should_cache("a" * CACHE_MAX_LEN)
    assert not should_cache("a" * (CACHE_MAX_LEN + 1))
    assert not should_cache("")


# --- config: play_pad_ms --------------------------------------------------

def test_config_play_pad_ms_default(tmp_path) -> None:
    """По умолчанию 1200 мс: пад — гарантия против сброса буфера PA."""
    from radio.config import load_config

    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.play_pad_ms == 1200


def test_play_pad_seconds_default_and_override() -> None:
    """``_play_pad_seconds(None)`` → 1200 мс; явное значение как есть, кламп >= 0."""
    from radio.tts import _play_pad_seconds

    assert _play_pad_seconds(None) == 1.2
    assert _play_pad_seconds(2000) == 2.0
    assert _play_pad_seconds(0) == 0.0
    assert _play_pad_seconds(-100) == 0.0


def test_apad_default_uses_1200ms(tmp_path, monkeypatch) -> None:
    """``apad=pad_len`` по умолчанию считается от 1200 мс (57600 сэмплов)."""
    media = tmp_path / "a.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(AudioConfig(), tmp_path)
    engine.play_file(media)

    command = next(c for c in seen if c[0] == "ffmpeg")
    filters = command[command.index("-af") + 1].split(",")
    assert filters[-1] == "apad=pad_len=57600"


def test_config_start_delay_ms_default_and_env(tmp_path, monkeypatch) -> None:
    """``start_delay_ms`` по умолчанию 150 мс; env RADIO_AUDIO_START_DELAY_MS."""
    from radio.config import load_config

    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.start_delay_ms == 150

    monkeypatch.setenv("RADIO_AUDIO_START_DELAY_MS", "250")
    assert load_config(tmp_path / "нет.yaml").audio.start_delay_ms == 250

    monkeypatch.setenv("RADIO_AUDIO_START_DELAY_MS", "0")
    assert load_config(tmp_path / "нет.yaml").audio.start_delay_ms == 0


def test_config_announce_max_default(tmp_path) -> None:
    """``announce_max`` по умолчанию 60 (потолок громкости объявлений)."""
    from radio.config import load_config

    assert load_config(tmp_path / "нет.yaml").audio.announce_max == 60


def test_config_start_delay_yaml(tmp_path) -> None:
    """``audio.start_delay_ms`` читается из yaml."""
    from radio.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text("audio:\n  start_delay_ms: 40\n  play_pad_ms: 900\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.audio.start_delay_ms == 40
    assert cfg.audio.play_pad_ms == 900


def test_config_sample_player_defaults(tmp_path) -> None:
    """Движок сэмплов по умолчанию ffmpeg, хвост 250 мс, громкость 40."""
    from radio.config import load_config

    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.sample_player == "ffmpeg"
    assert cfg.audio.sample_tail_ms == 250
    assert cfg.audio.sample_volume == 40


def test_config_sample_player_env_override(tmp_path, monkeypatch) -> None:
    """``RADIO_AUDIO_SAMPLE_*`` переопределяют движок/хвост/громкость."""
    from radio.config import load_config

    monkeypatch.setenv("RADIO_AUDIO_SAMPLE_PLAYER", "ffmpeg")
    monkeypatch.setenv("RADIO_AUDIO_SAMPLE_TAIL_MS", "500")
    monkeypatch.setenv("RADIO_AUDIO_SAMPLE_VOLUME", "70")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.sample_player == "ffmpeg"
    assert cfg.audio.sample_tail_ms == 500
    assert cfg.audio.sample_volume == 70


def test_config_sample_player_yaml(tmp_path) -> None:
    """Три поля ``audio.sample_*`` читаются из yaml."""
    from radio.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text(
        "audio:\n"
        "  sample_player: ffmpeg\n"
        "  sample_tail_ms: 0\n"
        "  sample_volume: 55\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.audio.sample_player == "ffmpeg"
    assert cfg.audio.sample_tail_ms == 0
    assert cfg.audio.sample_volume == 55


def test_config_sample_latency_ms_default_env_yaml(tmp_path, monkeypatch) -> None:
    """``sample_latency_ms``: 200 по умолчанию, env и yaml (0/null — без параметра)."""
    from radio.config import load_config

    assert load_config(tmp_path / "нет.yaml").audio.sample_latency_ms == 200

    monkeypatch.setenv("RADIO_AUDIO_SAMPLE_LATENCY_MS", "350")
    assert load_config(tmp_path / "нет.yaml").audio.sample_latency_ms == 350

    monkeypatch.setenv("RADIO_AUDIO_SAMPLE_LATENCY_MS", "0")
    assert load_config(tmp_path / "нет.yaml").audio.sample_latency_ms == 0
    monkeypatch.delenv("RADIO_AUDIO_SAMPLE_LATENCY_MS")

    path = tmp_path / "config.yaml"
    path.write_text("audio:\n  sample_latency_ms: 250\n", encoding="utf-8")
    assert load_config(path).audio.sample_latency_ms == 250

    path.write_text("audio:\n  sample_latency_ms: null\n", encoding="utf-8")
    assert load_config(path).audio.sample_latency_ms is None

    path.write_text("audio:\n  sample_latency_ms: -40\n", encoding="utf-8")
    assert load_config(path).audio.sample_latency_ms == 0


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

def test_play_file_wait_pad_false_skips_tail(tmp_path, monkeypatch) -> None:
    """``wait_pad=False``: пайплайн доигрывается, но хвостовая тишина не держится."""
    media = tmp_path / "jingle.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)

    def fake_run(command, **kwargs):
        clock.t += 0.5

    _patch_player(monkeypatch, fake_run)

    engine = TTS(AudioConfig(play_pad_ms=1500, sample_tail_ms=250), tmp_path)
    engine.play_file(media, wait_pad=False)

    assert clock.slept == []


def test_play_file_wait_pad_default_keeps_tail(tmp_path, monkeypatch) -> None:
    """По умолчанию (``wait_pad=True``) после пайплайна держим ``sample_tail_ms``."""
    media = tmp_path / "jingle.mp3"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 10.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: 2.0)

    clock = _Clock()
    monkeypatch.setattr(tts_module, "time", clock)
    _patch_player(
        monkeypatch,
        lambda command, **kw: setattr(clock, "t", clock.t + 0.5),
    )

    engine = TTS(AudioConfig(play_pad_ms=1500, sample_tail_ms=250), tmp_path)
    engine.play_file(media)

    assert clock.slept == [pytest.approx(0.25)]


def test_play_file_pad_ms_override_reaches_command(tmp_path, monkeypatch) -> None:
    """``pad_ms=0`` → ``apad=pad_len=0`` в ``-af`` (пад можно выключить точечно)."""
    media = tmp_path / "probe.wav"
    media.write_bytes(b"x")
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffmpeg")
    monkeypatch.setattr(tts_module, "playback_timeout", lambda _p, _c, **_kw: 5.0)
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _p: None)

    seen = _commands(monkeypatch)

    engine = TTS(AudioConfig(play_pad_ms=3000), tmp_path)
    engine.play_file(media, volume=0, pad_ms=0, wait_pad=False)

    command = next(c for c in seen if c[0] == "ffmpeg")
    filters = command[command.index("-af") + 1].split(",")
    assert "volume=0.00" in filters
    assert filters[-1] == "apad=pad_len=0"


def test_prepare_synthesizes_without_playback(tmp_path, monkeypatch) -> None:
    """prepare кладёт фразу в кеш и НЕ играет её."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    calls = _stub_synth(engine, monkeypatch)
    played = []
    monkeypatch.setattr(engine, "play_file", lambda *a, **k: played.append(a))
    path = engine.prepare("Выключение")
    assert path is not None
    assert path == engine.cache_path("Выключение")
    assert path.is_file()
    assert calls["n"] == 1
    assert played == []


def test_play_prepared_routes_to_play_file(tmp_path, monkeypatch) -> None:
    """play_prepared играет готовый файл через play_file с ducking."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    sample = tmp_path / "prepared.mp3"
    sample.write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(
        engine,
        "play_file",
        lambda path, duck=False, **kw: seen.update(path=path, duck=duck),
    )
    engine.play_prepared(sample, duck=True)
    assert seen == {"path": sample, "duck": True}


def test_slow_speak_logs_warning(tmp_path, monkeypatch, caplog) -> None:
    """Медленная озвучка (>2 с) пишет INFO, фазы — в DEBUG."""
    engine = TTS(AudioConfig(), tmp_path, NetConfig())
    cached = engine.cache_path("Громкость 5")
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"cached")
    clock = _Clock(1000.0)
    monkeypatch.setattr(tts_module, "time", clock)
    monkeypatch.setattr(tts_module, "resolve_player", lambda _pref: "ffplay")
    monkeypatch.setattr(tts_module, "_ffprobe_duration", lambda _path: 3.0)
    _patch_player(monkeypatch, lambda *a, **k: None)

    with caplog.at_level(logging.DEBUG):
        engine.speak("Громкость 5", duck=False)

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "TTS: синтез 0.00 с (кеш), проигрыш" in text
    assert "TTS: медленная озвучка" in text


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




# --- политика повторов синтеза и сигнал отказа -----------------------------

def test_speech_retry_policy_network_vs_other(tmp_path) -> None:
    """Попыток 5 у всех, но сетевым даём более длинные паузы."""
    import socket

    engine = TTS(
        AudioConfig(
            speech_attempts=5, speech_network_attempts=5, speech_timeout=8.0
        ),
        tmp_path,
        NetConfig(backoff=1.0),
    )
    attempts, attempts_for, timeout, backoff_for = engine._speech_retry_policy()

    assert attempts == 5
    assert timeout == 8.0
    assert attempts_for(socket.gaierror(-2, "Name or service not known")) == 5
    assert attempts_for(ConnectionRefusedError(111, "refused")) == 5
    assert attempts_for(TimeoutError("8 с")) == 5
    assert attempts_for(ValueError("429")) == 5
    # Сеть ждёт дольше: 1.5/2.25/3.4/5.1 с против 1/1/1/1 у обычных сбоев.
    assert backoff_for(ConnectionRefusedError(111, "refused")) == pytest.approx(
        SPEECH_NETWORK_BACKOFF
    )
    assert backoff_for(TimeoutError("8 с")) == pytest.approx(1.0)


def test_error_sound_path_is_none_when_missing(tmp_path) -> None:
    """Сигнал отдаётся только существующим файлом."""
    sound = tmp_path / "r2d2.mp3"
    sound.write_bytes(b"mp3")

    assert TTS(AudioConfig(error_sound=sound), tmp_path, NetConfig()).error_sound_path == sound
    missing = TTS(
        AudioConfig(error_sound=tmp_path / "nope.mp3"), tmp_path, NetConfig()
    )
    assert missing.error_sound_path is None
    assert TTS(AudioConfig(), tmp_path, NetConfig()).error_sound_path is None


# --- единый PCM-поток: pcm_command / stream_file ---------------------------

class _ChunkReader:
    """Заглушка stdout/stderr: отдаёт заранее заданные блоки."""

    def __init__(self, chunks) -> None:
        self.chunks = list(chunks)
        self.closed = False
        self.reads = []

    def read(self, size=-1):
        self.reads.append(size)
        return self.chunks.pop(0) if self.chunks else b""

    def close(self) -> None:
        self.closed = True


class _FfmpegProc:
    """Заглушка ffmpeg: stdout с блоками PCM, wait с заданным кодом."""

    def __init__(self, chunks, code: int = 0) -> None:
        self.stdout = _ChunkReader(chunks)
        self.stderr = _ChunkReader([])
        self.returncode = None
        self._code = code
        self.waited = False
        self.killed = False

    def wait(self, timeout=None):
        self.waited = True
        self.returncode = self._code
        return self._code

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class _CollectWriter:
    """Заглушка PcmWriter: копит записанные блоки."""

    def __init__(self) -> None:
        self.chunks = []

    def write(self, data) -> None:
        self.chunks.append(data)


def test_stream_file_writes_all_pcm_blocks_to_writer(tmp_path, monkeypatch) -> None:
    """PCM из ffmpeg блоками доходит до writer; процесс дожидается."""
    path = tmp_path / "phrase.mp3"
    path.write_bytes(b"mp3")
    process = _FfmpegProc([b"one", b"two"])
    commands = []
    monkeypatch.setattr(
        tts_module.subprocess,
        "Popen",
        lambda command, **kwargs: commands.append(list(command)) or process,
    )
    engine = TTS(AudioConfig(), tmp_path)
    writer = _CollectWriter()

    assert engine.stream_file(path, writer, 40) is True

    assert writer.chunks == [b"one", b"two"]
    assert process.waited
    assert process.stdout.closed
    command = commands[0]
    assert command[0] == "ffmpeg"
    assert command[command.index("-f") + 1] == "s16le"
    assert command[command.index("-ac") + 1] == "2"
    assert command[command.index("-ar") + 1] == "48000"
    filters = command[command.index("-af") + 1]
    assert "volume=0.40" in filters
    assert "areverse" not in filters  # fade выключен: нет буферизации фразы


def test_stream_file_ffmpeg_error_is_only_warning(tmp_path, monkeypatch, caplog) -> None:
    """Ненулевой код ffmpeg не бросает исключение — одна фраза могла не выйти."""
    path = tmp_path / "phrase.mp3"
    path.write_bytes(b"mp3")
    process = _FfmpegProc([], code=1)
    monkeypatch.setattr(
        tts_module.subprocess, "Popen", lambda command, **kwargs: process
    )
    engine = TTS(AudioConfig(), tmp_path)

    with caplog.at_level(logging.WARNING):
        assert engine.stream_file(path, _CollectWriter(), 50) is False

    assert any("ffmpeg завершился с ошибкой" in r.getMessage() for r in caplog.records)
