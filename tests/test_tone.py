"""Тесты общего тона (:mod:`radio.tone`) без звукового железа.

Плеер и ``pactl`` подменяются фейками: проверяем WAV, запуск ровно одного
процесса, смену громкости через sink-input, остановку и проглатывание ошибок.
"""

from __future__ import annotations

import array
import wave
from types import SimpleNamespace

from radio import tone as tone_mod
from radio.tone import Tone, find_player, parse_sink_input, write_tone_wav


class FakeProcess:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.terminated = 0
        self.killed = 0
        self.waits = []
        self.returncode = None

    def terminate(self) -> None:
        self.terminated += 1

    def kill(self) -> None:
        self.killed += 1

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode


class FakePopen:
    def __init__(self, pid: int = 4242, error=None) -> None:
        self.commands = []
        self.processes = []
        self.error = error
        self._pid = pid

    def __call__(self, command, **_kwargs):
        if self.error is not None:
            raise self.error
        self.commands.append(list(command))
        process = FakeProcess(self._pid + len(self.processes))
        self.processes.append(process)
        return process


def _fake_run(calls, sink_listing="", error=None):
    def run(command, **_kwargs):
        if error is not None:
            raise error
        calls.append(list(command))
        if list(command[:3]) == ["pactl", "list", "sink-inputs"]:
            return SimpleNamespace(stdout=sink_listing, returncode=0)
        return SimpleNamespace(stdout="", returncode=0)

    return run


def _read_samples(path) -> array.array:
    with wave.open(str(path), "rb") as handle:
        frames = handle.readframes(handle.getnframes())
    return array.array("h", frames)


def _zero_crossing_freq(samples: array.array, rate: int) -> float:
    crossings = 0
    previous = samples[0]
    for value in samples[1:]:
        if (previous < 0 <= value) or (previous >= 0 > value):
            crossings += 1
        previous = value
    duration = len(samples) / float(rate)
    return crossings / 2.0 / duration


def _peak_amplitude(samples: array.array) -> float:
    return max(abs(value) for value in samples) / 32767.0


def test_write_tone_wav_header_and_length(tmp_path):
    path = tmp_path / "tone.wav"
    assert write_tone_wav(str(path), 0.05) == str(path)
    with wave.open(str(path), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == tone_mod.TONE_RATE
        assert handle.getnframes() == int(tone_mod.TONE_RATE * 0.05)
        assert handle.readframes(10)


def test_beep_wav_frequency_duration_and_amplitude(tmp_path):
    path = tmp_path / "beep.wav"
    write_tone_wav(
        str(path),
        tone_mod.BEEP_SECONDS,
        tone_mod.BEEP_FREQ,
        amplitude=tone_mod.BEEP_AMPLITUDE,
    )
    with wave.open(str(path), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == tone_mod.TONE_RATE
        assert handle.getnframes() == int(tone_mod.TONE_RATE * tone_mod.BEEP_SECONDS)

    samples = _read_samples(path)
    duration = len(samples) / float(tone_mod.TONE_RATE)
    assert abs(duration - tone_mod.BEEP_SECONDS) < 0.001
    # Частота квантуется целым числом сэмплов периода, допускаем ~5%.
    frequency = _zero_crossing_freq(samples, tone_mod.TONE_RATE)
    assert abs(frequency - tone_mod.BEEP_FREQ) / tone_mod.BEEP_FREQ < 0.05
    assert abs(_peak_amplitude(samples) - tone_mod.BEEP_AMPLITUDE) < 0.01


def test_make_beep_returns_tone_with_legacy_params(tmp_path, monkeypatch):
    monkeypatch.setattr(tone_mod, "find_player", lambda: "paplay")
    beep = tone_mod.make_beep(directory=tmp_path)
    assert isinstance(beep, Tone)
    assert beep.path.endswith(tone_mod.BEEP_FILENAME)
    assert beep.player == "paplay"
    assert beep._seconds == tone_mod.BEEP_SECONDS
    assert beep._freq == tone_mod.BEEP_FREQ
    assert beep._amplitude == tone_mod.BEEP_AMPLITUDE
    with wave.open(beep.path, "rb") as handle:
        assert handle.getnframes() == int(
            tone_mod.TONE_RATE * tone_mod.BEEP_SECONDS
        )


def test_make_beep_without_player_is_none(monkeypatch):
    monkeypatch.setattr(tone_mod, "find_player", lambda: None)
    assert tone_mod.make_beep() is None


def test_default_cache_dir_is_persistent(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert tone_mod.default_cache_dir() == tmp_path / "aiy-radio"


def test_wav_is_recreated_if_deleted(tmp_path, monkeypatch):
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    assert (tmp_path / "tone.wav").is_file()

    (tmp_path / "tone.wav").unlink()
    tone.start(50)

    assert (tmp_path / "tone.wav").is_file()
    assert len(fake.commands) == 1


def test_parse_sink_input_by_pid():
    text = (
        "Sink Input #3\n"
        '    application.process.id = "111"\n'
        "Sink Input #7\n"
        '    application.process.id = "4242"\n'
    )
    assert parse_sink_input(text, 4242) == 7
    assert parse_sink_input(text, 999) is None


def test_find_player_prefers_paplay(monkeypatch):
    found = {"paplay", "aplay"}
    monkeypatch.setattr(
        tone_mod.shutil, "which", lambda name: name if name in found else None
    )
    assert find_player() == "paplay"
    found.discard("paplay")
    assert find_player() == "aplay"
    found.clear()
    assert find_player() is None


def test_start_launches_player_once(tmp_path, monkeypatch):
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    tone.start(50)  # повторный старт не плодит процессы
    assert len(fake.commands) == 1
    command = fake.commands[0]
    assert command[0] == "paplay"
    assert "--volume=32768" in command  # 50% в PA_VOLUME
    assert command[-1] == str(tmp_path / "tone.wav")
    assert tone.active is True


def test_start_after_finished_process_launches_again(tmp_path, monkeypatch):
    """Завершившийся процесс не блокирует следующий запуск (повторный писк)."""
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    assert len(fake.commands) == 1

    finished = FakeProcess(pid=5000)
    finished.returncode = 0  # poll() -> 0, процесс завершился
    tone._process = finished  # type: ignore[assignment]

    tone.start(60)
    assert len(fake.commands) == 2


def test_start_while_process_alive_is_noop(tmp_path, monkeypatch):
    """Пока процесс жив (poll() is None), повторный start ничего не делает."""
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    tone.start(60)
    assert len(fake.commands) == 1
    assert fake.processes[0].returncode is None


def test_start_without_volume_omits_flag(tmp_path, monkeypatch):
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(None)
    assert not any(arg.startswith("--volume=") for arg in fake.commands[0])


def test_set_volume_uses_pactl_sink_input(tmp_path, monkeypatch):
    fake = FakePopen(pid=4242)
    calls = []
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    monkeypatch.setattr(
        tone_mod.subprocess,
        "run",
        _fake_run(
            calls,
            'Sink Input #7\n\tapplication.process.id = "4242"\n',
        ),
    )
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    tone.set_volume(37)
    assert ["pactl", "set-sink-input-volume", "7", "37%"] in calls
    assert len(fake.commands) == 1  # перезапуска не было


def test_set_volume_restarts_when_sink_input_missing(tmp_path, monkeypatch):
    fake = FakePopen(pid=4242)
    calls = []
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    monkeypatch.setattr(
        tone_mod.subprocess,
        "run",
        _fake_run(calls, 'Sink Input #1\n\tapplication.process.id = "9999"\n'),
    )
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    tone.set_volume(30)
    assert len(fake.commands) == 2  # старый остановлен, новый запущен
    assert fake.processes[0].terminated == 1
    assert "--volume=19660" in fake.commands[1]  # 30%


def test_stop_terminates_process(tmp_path, monkeypatch):
    fake = FakePopen()
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)
    tone.stop()
    assert fake.processes[0].terminated == 1
    assert fake.processes[0].waits and fake.processes[0].waits[0] <= 0.3
    assert tone.active is False
    tone.stop()  # повторная остановка безопасна


def test_errors_are_swallowed(tmp_path, monkeypatch):
    fake = FakePopen(error=OSError("нет paplay"))
    monkeypatch.setattr(tone_mod.subprocess, "Popen", fake)
    tone = Tone(path=tmp_path / "tone.wav", player="paplay")
    tone.start(50)  # не бросает
    assert tone.active is False
    tone.set_volume(70)  # тоже не бросает
    tone.stop()

    calls = []
    monkeypatch.setattr(
        tone_mod.subprocess, "run", _fake_run(calls, error=OSError("нет pactl"))
    )
    monkeypatch.setattr(tone_mod.subprocess, "Popen", FakePopen())
    tone.start(50)
    tone.set_volume(20)  # ошибка pactl → перезапуск, но без исключения


def test_no_player_does_not_start(tmp_path):
    tone = Tone(path=tmp_path / "tone.wav", player=None)
    tone.start(50)
    tone.set_volume(50)
    tone.stop()
    assert tone.active is False
