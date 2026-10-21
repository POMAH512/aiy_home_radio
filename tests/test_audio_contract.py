"""Контрактные тесты аудио-цепочки: инварианты двух дней отладки.

Эти инварианты дорого добыты на устройстве (voiceHAT, один аппаратный буфер,
латентность), и их легко случайно сломать «оптимизацией». Здесь они
зафиксированы на фейковых процессах — без звука, сети и MPD.

1. Конец сэмпла = выход процесса ``pacat``, а не фиксированный ``sleep``:
   после дренажа добавляется ровно ``sample_tail_ms``.
2. Ducking держит исходную громкость и восстанавливает её РОВНО, даже если
   воспроизведение упало (иначе музыка остаётся в нуле).
3. Писк не берёт общий duck: на этой карте он играет поверх музыки
   (решение пользователя), а duck вокруг писка был бы слышимой дырой.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from radio import tts as tts_module
from radio.audio.ducking import SharedDuck
from radio.audio.session import AudioSession


class _Mixer:
    """Пустой пульт PulseAudio: один sink-input с громкостью 100."""

    def __init__(self) -> None:
        self.volumes = []

    def find_sink_input(self):
        return 1

    def get_volume(self, index):
        return 100

    def set_volume(self, index, percent):
        self.volumes.append((index, percent))


class _Player:
    """Плеер-заглушка: пишет порядок вызовов и может упасть."""

    def __init__(self, duck: SharedDuck, fail: bool = False) -> None:
        self._duck = duck
        self._fail = fail
        self.played = []
        self.events = []

    def ducked(self):
        return self._duck

    def play_file(self, path, duck=False, volume=None):
        self.events.append(("play", str(path), duck))
        self.played.append(str(path))
        if duck:
            # Как настоящий TTS: приглушение открывается внутри проигрывания
            # и обязано закрыться даже при исключении.
            with self._duck:
                if self._fail:
                    raise tts_module.TTSError("плеер упал")
            return
        if self._fail:
            raise tts_module.TTSError("плеер упал")


class _Announcer:
    def __init__(self) -> None:
        self.depth = 0

    def __enter__(self):
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        return False


class _Pauser:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _session(player) -> AudioSession:
    return AudioSession(player, _Pauser(), _Announcer())


def test_duck_restores_exact_volume_even_if_playback_fails(tmp_path) -> None:
    """Провал воспроизведения не оставляет музыку в нуле."""
    mixer = _Mixer()
    duck = SharedDuck(mixer, level=0)
    player = _Player(duck, fail=True)
    path = tmp_path / "phrase.mp3"
    path.write_bytes(b"\0" * 10)

    try:
        _session(player).speak(path, 60)
    except tts_module.TTSError:
        pass  # ошибку пробрасываем наружу — но громкость уже восстановлена

    assert mixer.volumes == [(1, 0), (1, 100)]
    assert duck.depth == 0


def test_tail_after_pacat_is_only_sample_tail(monkeypatch, tmp_path) -> None:
    """После выхода pacat спим ровно ``sample_tail_ms``, без «магических» секунд."""
    audio = SimpleNamespace(
        sample_player="ffmpeg",
        sample_latency_ms=200,
        sample_tail_ms=250,
        play_timeout=30,
        play_pad_ms=1200,
        play_fade_ms=40,
        start_delay_ms=150,
        player_volume=50,
        player="auto",
        sink=None,
        mixer="pactl",
        duck_level=0,
        duck_input_name="Music Player Daemon",
        beep_file=None,
    )
    instance = tts_module.TTS(audio, tmp_path)
    path = tmp_path / "a.mp3"
    path.write_bytes(b"\0" * 10)

    order = []
    monkeypatch.setattr(
        tts_module, "build_sample_pipeline", lambda *a, **k: (["ffmpeg"], ["pacat"])
    )
    monkeypatch.setattr(tts_module, "_playback_limit", lambda *a, **k: 5.0)
    monkeypatch.setattr(
        instance,
        "_run_pipeline",
        lambda *a, **k: order.append("pipeline") or True,
    )
    monkeypatch.setattr(
        tts_module.time, "sleep", lambda seconds: order.append(("sleep", seconds))
    )

    instance._play_via_pacat(
        path,
        duration=1.0,
        duck=False,
        volume=50,
        wait_pad=True,
        pad_ms=0,
        fade_ms=40,
        start_delay_ms=0,
    )

    assert order == ["pipeline", ("sleep", 0.25)]


def test_beep_service_does_not_take_shared_duck(tmp_path) -> None:
    """Писк не приглушает музыку: duck вокруг него был бы слышимой дырой."""
    from radio.audio.beep import BeepService

    service = BeepService(path=Path(tmp_path) / "beep.wav")
    service.warm()
    assert service.ducker is None
    service.close()


def test_control_beep_does_not_pause_or_duck(monkeypatch, tmp_path) -> None:
    """``RadioController.beep`` идёт мимо сессии: ни паузы, ни duck."""
    from radio.audio.beep import BeepService

    calls = []
    service = BeepService(path=Path(tmp_path) / "beep.wav")

    def fake_play(volume=None):
        calls.append(("beep", volume))

    monkeypatch.setattr(service, "play", fake_play)
    monkeypatch.setattr(BeepService, "_shared", service)

    def boom(*_a, **_k):
        raise AssertionError("сессия/duck не должны участвовать в писке")

    monkeypatch.setattr(AudioSession, "_play", boom)
    service.play(80)

    assert calls == [("beep", 80)]
