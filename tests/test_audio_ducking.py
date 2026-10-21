"""Тесты общего рефкаунта ducking и пульта PulseMixer."""

from __future__ import annotations

import pytest

from radio.audio.ducking import SharedDuck
from radio.audio.mixer import PulseMixer
from radio.config import AudioConfig
from radio.tts import TTS


class _FakeMixer(PulseMixer):
    """Фейковый пульт: помнит громкость и считает обращения."""

    def __init__(
        self,
        sink: int = 7,
        volume: int = 100,
        missing: bool = False,
        volume_known: bool = True,
    ) -> None:
        self.sink = sink
        self.volume = volume
        self.missing = missing
        self.volume_known = volume_known
        self.find_calls = 0
        self.get_calls = 0
        self.set_calls: list[tuple[int, int]] = []

    def find_sink_input(self):
        self.find_calls += 1
        return None if self.missing else self.sink

    def get_volume(self, index: int):
        self.get_calls += 1
        return self.volume if self.volume_known else None

    def set_volume(self, index: int, percent: int) -> None:
        self.set_calls.append((index, percent))
        self.volume = percent


def test_nested_duck_reads_once_ducks_once_restores_once() -> None:
    """Два вложенных ``with``: 1 get, 2 set — (level) на входе и (original) на выходе."""
    mixer = _FakeMixer(volume=100)
    duck = SharedDuck(mixer, 25)

    with duck:
        assert mixer.set_calls == [(7, 25)]
        with duck:
            assert duck.depth == 2
            assert mixer.set_calls == [(7, 25)]
        assert duck.depth == 1
        assert mixer.set_calls == [(7, 25)]

    assert mixer.set_calls == [(7, 25), (7, 100)]
    # get: вход + проверка после восстановления (она же ловит «осталось 0»).
    assert mixer.get_calls == 2
    assert mixer.find_calls == 1
    assert duck.depth == 0
    assert not duck.active


def test_second_entry_does_not_reread_current_volume() -> None:
    """Второй вход не читает громкость: фейк вернул бы уже 0."""
    mixer = _FakeMixer(volume=90)
    duck = SharedDuck(mixer, 30)

    with duck:
        assert mixer.get_calls == 1
        with duck:
            assert mixer.get_calls == 1
            with duck:
                assert mixer.get_calls == 1

    # Внутри блока get ровно один (проверки нет), плюс один на выходе.
    assert mixer.get_calls == 2
    assert mixer.set_calls == [(7, 30), (7, 90)]


def test_exception_inside_block_still_restores() -> None:
    """Исключение внутри блока не мешает восстановлению на выходе."""
    mixer = _FakeMixer(volume=80)

    with pytest.raises(RuntimeError):
        with SharedDuck(mixer, 10):
            assert mixer.set_calls == [(7, 10)]
            raise RuntimeError("boom")

    assert mixer.set_calls == [(7, 10), (7, 80)]
    assert mixer.volume == 80


def test_missing_sink_input_is_noop_and_balanced() -> None:
    """Sink-input не найден: ни одного set, без исключений, глубина сбалансирована."""
    mixer = _FakeMixer(missing=True)

    with SharedDuck(mixer, 20):
        with SharedDuck(mixer, 20):
            pass

    assert mixer.set_calls == []
    assert mixer.get_calls == 0


def test_unknown_volume_skips_ducking() -> None:
    """Громкость не прочитана → нечего восстанавливать, set не вызывается."""
    mixer = _FakeMixer(volume_known=False)

    with SharedDuck(mixer, 20):
        pass

    assert mixer.get_calls == 1
    assert mixer.set_calls == []


def test_zero_original_volume_is_restored() -> None:
    """Исходная громкость 0 легальна: восстанавливаем именно 0."""
    mixer = _FakeMixer(volume=0)

    with SharedDuck(mixer, 40):
        assert mixer.set_calls == [(7, 40)]

    assert mixer.set_calls == [(7, 40), (7, 0)]


def test_sequential_pairs_read_and_restore_each_time() -> None:
    """Не вложенные пары вход/выход: каждый раз заново читаем и восстанавливаем."""
    mixer = _FakeMixer(volume=100)
    duck = SharedDuck(mixer, 25)

    with duck:
        pass
    with duck:
        pass

    assert mixer.find_calls == 2
    assert mixer.get_calls == 4
    assert mixer.set_calls == [(7, 25), (7, 100), (7, 25), (7, 100)]


def test_custom_restore_called_once_on_last_exit() -> None:
    """Колбэк restore заменяет set_volume и вызывается только на последнем выходе."""
    mixer = _FakeMixer(volume=70)
    restored: list[int] = []
    duck = SharedDuck(mixer, 15, restore=restored.append)

    with duck:
        with duck:
            pass
        assert restored == []

    assert restored == [70]
    assert mixer.set_calls == [(7, 15)]


class _Proc:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def test_pulse_mixer_uses_injected_run() -> None:
    """PulseMixer не создаёт subprocess: всё идёт через переданный ``run``."""
    calls: list[list[str]] = []
    outputs = {
        "list": (
            "Sink Input #7\n"
            "\tProperties:\n"
            '\t\tapplication.name = "Music Player Daemon"\n'
            "\tVolume: front-left: 65536 / 42% / 0.00 dB\n"
        ),
        "get": "Volume: front-left: 65536 / 55% / 0.00 dB\n",
    }

    def run(args, timeout=5.0):
        calls.append(list(args))
        if args[:2] == ["list", "sink-inputs"]:
            return _Proc(outputs["list"])
        if args[0] == "get-sink-input-volume":
            return _Proc(outputs["get"])
        return _Proc("")

    mixer = PulseMixer(run, "Music Player Daemon")
    assert mixer.find_sink_input() == 7
    assert mixer.get_volume(7) == 42
    assert mixer.get_volume(8) == 55  # резерв get-sink-input-volume
    mixer.set_volume(7, 999)
    assert calls[-1] == ["set-sink-input-volume", "7", "150%"]


def _fake_pactl_run(state: dict, calls: list[list[str]]):
    """Фейковый ``_run_mixer`` с состоянием громкости sink-input #7."""

    def run(args, timeout: float = 5.0):
        calls.append(list(args))
        if args[:2] == ["list", "sink-inputs"]:
            return _Proc(
                "Sink Input #7\n"
                "\tProperties:\n"
                '\t\tapplication.name = "Music Player Daemon"\n'
                f"\tVolume: front-left: 65536 / {state['volume']}% / 0.00 dB\n"
            )
        if args[:1] == ["set-sink-input-volume"]:
            state["volume"] = int(args[2].rstrip("%"))
        return _Proc("")

    return run


def test_tts_nested_ducked_restores_original_volume(tmp_path, monkeypatch) -> None:
    """Совместимость: ``TTS._ducked()`` дважды вложенно возвращает исходные 100%."""
    engine = TTS(
        AudioConfig(
            duck_input_name="Music Player Daemon",
            duck_level=20,
        ),
        tmp_path,
    )
    state = {"volume": 100}
    calls: list[list[str]] = []
    monkeypatch.setattr(engine, "_run_mixer", _fake_pactl_run(state, calls))

    with engine._ducked():
        assert state["volume"] == 20
        with engine._ducked():
            assert state["volume"] == 20
        assert state["volume"] == 20

    assert state["volume"] == 100
    assert [c for c in calls if c[0] == "set-sink-input-volume"] == [
        ["set-sink-input-volume", "7", "20%"],
        ["set-sink-input-volume", "7", "100%"],
    ]
    assert engine.find_sink_input() == 7
    assert engine.get_sink_input_volume(7) == 100


class _StubbornMixer(_FakeMixer):
    """Первый set_volume после ducking не доходит (гонка с пересозданием потока)."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.ignored = 0

    def set_volume(self, index: int, percent: int) -> None:
        if self.set_calls and percent != self.volume and self.ignored == 0:
            self.ignored += 1
            self.set_calls.append((index, percent))
            return
        super().set_volume(index, percent)


def test_restore_is_verified_and_retried(caplog) -> None:
    """Громкость осталась на duck_level — повтор, а не тихая музыка."""
    mixer = _StubbornMixer(volume=100)
    with SharedDuck(mixer, 0):
        pass

    assert mixer.set_calls == [(7, 0), (7, 100), (7, 100)]
    assert mixer.volume == 100
    assert any("не вернулась" in rec.message for rec in caplog.records)
