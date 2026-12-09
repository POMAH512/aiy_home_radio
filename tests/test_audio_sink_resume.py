"""Тесты «разбуживания» sink'а перед воспроизведением.

На voiceHAT после ``module-suspend-on-idle`` первый ``pacat`` встаёт на
записи, и объявление повторяет фразу (слышно дважды). Перед запуском потока
отправляем ``pactl suspend-sink <sink> 0`` - проверено на устройстве.
"""

from __future__ import annotations

from radio import tts as tts_module
from radio.audio import pacat as pacat_module
from radio.audio.pacat import ensure_sink_active, sink_resume_target
from radio.config import AudioConfig
from radio.tts import TTS


class _Completed:
    """Заглушка ``subprocess.CompletedProcess``."""

    def __init__(self, code: int = 0) -> None:
        self.returncode = code


def _patch_run(monkeypatch, *, code: int = 0, error=None):
    """Подменяет ``subprocess.run`` и копит вызовы."""
    calls = []

    def run(command, **kwargs):
        calls.append((list(command), kwargs))
        if error is not None:
            raise error
        return _Completed(code)

    monkeypatch.setattr(pacat_module.subprocess, "run", run)
    return calls


def test_sink_resume_target_defaults() -> None:
    assert sink_resume_target(None) == "@DEFAULT_SINK@"
    assert sink_resume_target("") == "@DEFAULT_SINK@"
    assert sink_resume_target("default") == "@DEFAULT_SINK@"
    assert sink_resume_target("@DEFAULT_SINK@") == "@DEFAULT_SINK@"


def test_sink_resume_target_explicit() -> None:
    assert sink_resume_target("voicehat") == "voicehat"


def test_ensure_sink_active_runs_pactl(monkeypatch) -> None:
    calls = _patch_run(monkeypatch)
    assert ensure_sink_active("voicehat", mixer="/usr/bin/pactl") is True
    command, kwargs = calls[0]
    assert command == [
        "/usr/bin/pactl",
        "suspend-sink",
        "voicehat",
        "0",
    ]
    assert kwargs["env"]["LC_ALL"] == "C"
    assert kwargs["check"] is False


def test_ensure_sink_active_uses_default_sink(monkeypatch) -> None:
    calls = _patch_run(monkeypatch)
    assert ensure_sink_active(None, mixer="pactl") is True
    assert calls[0][0][2] == "@DEFAULT_SINK@"


def test_ensure_sink_active_swallows_oserror(monkeypatch) -> None:
    _patch_run(monkeypatch, error=OSError("нет pactl"))
    assert ensure_sink_active(None) is False


def test_ensure_sink_active_nonzero_code(monkeypatch) -> None:
    _patch_run(monkeypatch, code=1)
    assert ensure_sink_active(None) is False


def test_open_writer_wakes_sink(monkeypatch, tmp_path) -> None:
    engine = TTS(AudioConfig(), tmp_path)
    seen = []

    def fake_ensure(device=None, mixer=None):
        seen.append((device, mixer))
        return True

    monkeypatch.setattr(tts_module, "ensure_sink_active", fake_ensure)
    monkeypatch.setattr(tts_module, "PcmWriter", lambda **kwargs: object())
    engine.open_writer()
    assert seen == [(AudioConfig().sink, engine._mixer())]


def test_run_pipeline_wakes_sink(monkeypatch, tmp_path) -> None:
    engine = TTS(AudioConfig(), tmp_path)
    seen = []

    def fake_ensure(device=None, mixer=None):
        seen.append(device)
        return True

    monkeypatch.setattr(tts_module, "ensure_sink_active", fake_ensure)
    monkeypatch.setattr(tts_module, "run_pipeline", lambda *a, **k: True)
    assert engine._run_pipeline(["ffmpeg"], ["pacat"]) is True
    assert seen == [AudioConfig().sink]
