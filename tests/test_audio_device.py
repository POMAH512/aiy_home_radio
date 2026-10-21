"""``audio.sink`` доходит до ``pacat --device`` у сэмплов, писка и потока."""

from __future__ import annotations

from pathlib import Path

import pytest

from radio.audio import beep as beep_module
from radio.audio.beep import BeepService
from radio.audio.pacat import build_pacat_command, build_sample_pipeline
from radio.audio.stream import build_stream_command
from radio.config import AudioConfig
from radio.tts import TTS

SINK = "alsa_output.platform-soc_sound.stereo-fallback"


def _device_flags(command):
    return [part for part in command if part.startswith("--device=")]


# --- сборка команды -------------------------------------------------------


def test_pacat_gets_explicit_sink() -> None:
    command = build_pacat_command(200, device=SINK)

    assert f"--device={SINK}" in command
    assert command.index("--device=" + SINK) < command.index("--latency-msec")


@pytest.mark.parametrize("device", [None, "", "default", "@DEFAULT_SINK@"])
def test_pacat_omits_device_for_default_sink(device) -> None:
    """``pacat`` падает на ``--device=default``: флаг не передаём вовсе."""
    assert _device_flags(build_pacat_command(200, device=device)) == []


def test_sample_pipeline_passes_sink_to_pacat() -> None:
    _ffmpeg, pacat = build_sample_pipeline(Path("/tmp/a.mp3"), device=SINK)

    assert f"--device={SINK}" in pacat


def test_stream_command_uses_same_rule() -> None:
    assert f"--device={SINK}" in build_stream_command(SINK, 200)
    assert _device_flags(build_stream_command("@DEFAULT_SINK@", 200)) == []


# --- TTS.play_file: sink из конфига --------------------------------------


def test_tts_sample_pipeline_uses_config_sink(tmp_path, monkeypatch) -> None:
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    engine = TTS(AudioConfig(sink=SINK, sample_player="ffmpeg"), tmp_path)
    seen = []

    def fake_run(ffmpeg_command, pacat_command, timeout=None):
        seen.append((ffmpeg_command, pacat_command))
        return True

    monkeypatch.setattr(engine, "_run_pipeline", fake_run)
    engine._play_via_pacat(
        media,
        duration=None,
        duck=False,
        volume=40,
        wait_pad=False,
        pad_ms=0,
        fade_ms=0,
        start_delay_ms=0,
    )

    assert seen, "пайплайн не запускался"
    assert f"--device={SINK}" in seen[0][1]


def test_tts_sample_pipeline_omits_default_sink(tmp_path, monkeypatch) -> None:
    media = tmp_path / "phrase.mp3"
    media.write_bytes(b"x")
    engine = TTS(AudioConfig(sink="@DEFAULT_SINK@"), tmp_path)
    seen = []

    monkeypatch.setattr(
        engine,
        "_run_pipeline",
        lambda ffmpeg_command, pacat_command, timeout=None: seen.append(pacat_command)
        or True,
    )
    engine._play_via_pacat(
        media,
        duration=None,
        duck=False,
        volume=40,
        wait_pad=False,
        pad_ms=0,
        fade_ms=0,
        start_delay_ms=0,
    )

    assert _device_flags(seen[0]) == []


# --- писк ----------------------------------------------------------------


class _Stdin:
    def __init__(self):
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    def close(self) -> None:
        pass


class _Proc:
    def __init__(self):
        self.stdin = _Stdin()
        self.stdout = None
        self.stderr = None
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


def _patch_beep_popen(monkeypatch):
    commands = []
    process = _Proc()

    def popen(command, **kwargs):
        commands.append(list(command))
        return process

    monkeypatch.setattr(beep_module.subprocess, "Popen", popen)
    monkeypatch.setattr(
        beep_module.shutil, "which", lambda name: name if name == "pacat" else None
    )
    return commands


def test_beep_pacat_uses_config_sink(monkeypatch) -> None:
    commands = _patch_beep_popen(monkeypatch)
    service = BeepService(sink=SINK)

    assert service._play_through_pacat(50) is True
    assert f"--device={SINK}" in commands[0]


def test_beep_pacat_omits_default_sink(monkeypatch) -> None:
    commands = _patch_beep_popen(monkeypatch)
    service = BeepService(sink="@DEFAULT_SINK@")

    assert service._play_through_pacat(50) is True
    assert _device_flags(commands[0]) == []


def test_beep_shared_resolves_sink_from_config(monkeypatch) -> None:
    monkeypatch.setattr(beep_module, "_configured_sink", lambda: SINK)
    monkeypatch.setattr(BeepService, "_shared", None)

    service = BeepService.shared()

    assert service.sink == SINK
