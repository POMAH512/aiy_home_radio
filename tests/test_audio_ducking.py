"""Тесты общего рефкаунта ducking и пульта PulseMixer."""

from __future__ import annotations

import logging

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
        if self.missing or not self.volume_known:
            return None
        return self.volume

    def set_volume(self, index: int, percent: int) -> bool:
        self.set_calls.append((index, percent))
        self.volume = percent
        return True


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
    # get: вход + проверка duck'а, затем перечитывание перед restore + проверка.
    assert mixer.get_calls == 4
    assert mixer.find_calls == 1
    assert duck.depth == 0
    assert not duck.active


def test_second_entry_does_not_reread_current_volume() -> None:
    """Второй вход не читает громкость: фейк вернул бы уже 0."""
    mixer = _FakeMixer(volume=90)
    duck = SharedDuck(mixer, 30)

    with duck:
        assert mixer.get_calls == 2
        with duck:
            assert mixer.get_calls == 2
            with duck:
                assert mixer.get_calls == 2

    # Внутри блока get: исходная + проверка duck'а; на выходе — ещё две.
    assert mixer.get_calls == 4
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
    # На цикл: исходная + проверка duck'а, перечитывание + проверка restore.
    assert mixer.get_calls == 8
    assert mixer.set_calls == [(7, 25), (7, 100), (7, 25), (7, 100)]


class _Proc:
    def __init__(
        self, stdout: str = "", returncode: int = 0, stderr: str = ""
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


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
    assert mixer.set_volume(7, 999) is True
    assert calls[-1] == ["set-sink-input-volume", "7", "150%"]


def test_pulse_mixer_set_volume_nonzero_returns_false(caplog) -> None:
    """Ненулевой код ``pactl`` → False и WARNING с stderr, а не тихий успех."""
    caplog.set_level(logging.WARNING)

    def run(args, timeout=5.0):
        return _Proc("", returncode=1, stderr="Failure: Invalid volume")

    mixer = PulseMixer(run, "Music Player Daemon")
    assert mixer.set_volume(7, 50) is False
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("Invalid volume" in rec.message for rec in warnings)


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

    def __init__(
        self,
        sink: int = 7,
        volume: int = 100,
        missing: bool = False,
        volume_known: bool = True,
    ) -> None:
        super().__init__(sink, volume, missing, volume_known)
        self.ignored = 0

    def set_volume(self, index: int, percent: int) -> bool:
        if self.set_calls and percent != self.volume and self.ignored == 0:
            self.ignored += 1
            self.set_calls.append((index, percent))
            return True
        return super().set_volume(index, percent)


def test_restore_is_verified_and_retried(caplog) -> None:
    """Громкость осталась на duck_level — повтор, а не тихая музыка."""
    mixer = _StubbornMixer(volume=100)
    with SharedDuck(mixer, 0):
        pass

    assert mixer.set_calls == [(7, 0), (7, 100), (7, 100)]
    assert mixer.volume == 100
    assert any("не вернулась" in rec.message for rec in caplog.records)


class _RefusingMixer(_FakeMixer):
    """duck-set отвергнут (``PulseMixer.set_volume`` вернул False)."""

    def set_volume(self, index: int, percent: int) -> bool:
        self.set_calls.append((index, percent))
        return False


def test_duck_rejected_is_warning_and_announcement_survives(caplog) -> None:
    """Отказ set не поднимает исключение, но пишет WARNING и делает один повтор."""
    caplog.set_level(logging.WARNING)
    mixer = _RefusingMixer(volume=100)

    with SharedDuck(mixer, 0):
        pass  # объявление не должно падать

    assert mixer.set_calls[:2] == [(7, 0), (7, 0)]  # ровно одна повторная попытка
    assert mixer.volume == 100
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("duck не применился" in rec.message for rec in warnings)
    assert any("100" in rec.message for rec in warnings)


class _IgnoringMixer(_FakeMixer):
    """set_volume «успешен», но громкость фактически не меняется."""

    def set_volume(self, index: int, percent: int) -> bool:
        self.set_calls.append((index, percent))
        return True


def test_duck_not_applied_is_warning(caplog) -> None:
    """Фактическая громкость после duck'а не 0 → WARNING, а не DEBUG."""
    caplog.set_level(logging.WARNING)
    mixer = _IgnoringMixer(volume=100)

    with SharedDuck(mixer, 0):
        assert mixer.volume == 100

    assert mixer.set_calls[0] == (7, 0)
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("duck не применился" in rec.message for rec in warnings)
    assert any("100" in rec.message for rec in warnings)


def test_user_volume_change_during_announcement_is_not_overwritten(caplog) -> None:
    """Правка громкости во время объявления не затирается восстановлением."""
    caplog.set_level(logging.INFO)
    mixer = _FakeMixer(volume=100)

    with SharedDuck(mixer, 0):
        mixer.volume = 55  # MPD/пользователь уже выставил новую громкость

    assert mixer.volume == 55
    assert (7, 100) not in mixer.set_calls
    assert any("восстановление пропущено" in rec.message for rec in caplog.records)
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]


def test_restore_skipped_when_sink_input_disappeared(caplog) -> None:
    """Sink-input исчез — восстанавливать нечего, поэтому нет ни set, ни WARNING."""
    caplog.set_level(logging.INFO)
    mixer = _FakeMixer(volume=100)

    with SharedDuck(mixer, 0):
        mixer.missing = True

    assert (7, 100) not in mixer.set_calls
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]


class _DeadRestoreMixer(_FakeMixer):
    """duck применяется, а любой последующий set игнорируется."""

    def set_volume(self, index: int, percent: int) -> bool:
        self.set_calls.append((index, percent))
        if len(self.set_calls) == 1:
            self.volume = percent
        return True


def test_restore_mismatch_after_retry_logs_actual(caplog) -> None:
    """После одной повторной попытки расхождение видно в WARNING с фактом."""
    caplog.set_level(logging.WARNING)
    mixer = _DeadRestoreMixer(volume=100)

    with SharedDuck(mixer, 0):
        pass

    assert mixer.set_calls == [(7, 0), (7, 100), (7, 100)]  # duck + restore + retry
    assert mixer.volume == 0
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("после повтора" in rec.message for rec in warnings)
    assert any("фактическая 0" in rec.message for rec in warnings)


class _RecreatedMixer:
    """Поток MPD пересоздан: старый индекс мёртв, новый унаследовал 0%."""

    def __init__(self) -> None:
        self.sink = 7
        self.volumes = {7: 100}
        self.set_calls: list = []

    def find_sink_input(self):
        return self.sink

    def get_volume(self, index: int):
        return self.volumes.get(index)

    def set_volume(self, index: int, percent: int) -> bool:
        self.set_calls.append((index, percent))
        self.volumes[index] = percent
        return True


def test_unduck_restores_into_recreated_sink_input() -> None:
    """Старый поток исчез — громкость возвращается в новый, а не в мёртвый."""
    mixer = _RecreatedMixer()

    with SharedDuck(mixer, 0):
        assert mixer.set_calls == [(7, 0)]
        # MPD пересоздал поток: индекс 8, громкость унаследована из duck (0%).
        mixer.sink = 8
        mixer.volumes = {8: 0}

    assert mixer.set_calls == [(7, 0), (8, 100)]
    assert mixer.volumes[8] == 100
