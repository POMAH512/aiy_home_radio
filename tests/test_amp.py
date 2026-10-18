"""Тесты усилителя voiceHAT (``radio.amp``) — без реального GPIO/subprocess."""

from __future__ import annotations

from radio import amp


class FakeResult:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode


class FakeRunner:
    """Запоминает команды; для ``get`` отдаёт заданную последовательность уровней."""

    def __init__(self, levels=None):
        self.levels = list(levels or [])
        self.commands = []

    def __call__(self, args):
        self.commands.append(list(args))
        if args[:2] == ["raspi-gpio", "get"]:
            level = self.levels.pop(0) if self.levels else 0
            return FakeResult(stdout=f"GPIO 16: level={level} fsel=1 func=OUTPUT\n")
        return FakeResult(returncode=0)


# --- read_amp_level -------------------------------------------------------

def test_read_amp_level_parses() -> None:
    assert amp.read_amp_level(runner=lambda a: FakeResult("GPIO 16: level=1 fsel=1 func=OUTPUT")) == 1
    assert amp.read_amp_level(runner=lambda a: FakeResult("GPIO 16: level=0 ...")) == 0


def test_read_amp_level_garbage_or_error_is_none() -> None:
    assert amp.read_amp_level(runner=lambda a: FakeResult("мусор без уровня")) is None

    def boom(_args):
        raise OSError("raspi-gpio не найден")

    assert amp.read_amp_level(runner=boom) is None


# --- set_amp --------------------------------------------------------------

def test_set_amp_ok_and_fail() -> None:
    assert amp.set_amp(16, True, runner=lambda a: FakeResult(returncode=0)) is True
    assert amp.set_amp(16, False, runner=lambda a: FakeResult(returncode=1)) is False

    def boom(_args):
        raise OSError("нет команды")

    assert amp.set_amp(16, True, runner=boom) is False


# --- ensure_amp -----------------------------------------------------------

def test_ensure_amp_card_absent() -> None:
    """Нет ALSA-карты — ничего не делаем (команды не вызываются)."""
    runner = FakeRunner(levels=[])
    ok = amp.ensure_amp(runner=runner, card_present=lambda: False)
    assert ok is False
    assert runner.commands == []


def test_ensure_amp_already_on() -> None:
    """Пин уже ON — возвращаем True, ``set`` не зовём."""
    runner = FakeRunner(levels=[1])
    ok = amp.ensure_amp(runner=runner, card_present=lambda: True)
    assert ok is True
    assert runner.commands == [["raspi-gpio", "get", "16"]]


def test_ensure_amp_turns_on_by_pin() -> None:
    """Пин OFF → ``set ... dh`` один раз, повторное чтение ON → True."""
    runner = FakeRunner(levels=[0, 1])
    ok = amp.ensure_amp(runner=runner, card_present=lambda: True)
    assert ok is True
    assert runner.commands == [
        ["raspi-gpio", "get", "16"],
        ["raspi-gpio", "set", "16", "op", "dh"],
        ["raspi-gpio", "get", "16"],
    ]


def test_ensure_amp_fallback_cycles_mpd() -> None:
    """Пин всё ещё OFF и MPD играет → STOP→START, результат по финальному чтению."""
    runner = FakeRunner(levels=[0, 0, 1])
    calls = []
    slept = []

    class MPD:
        def status(self):
            return {"state": "play"}

        def current(self):
            return {"file": "a.ogg"}

        def stop(self):
            calls.append("stop")

        def play(self):
            calls.append("play")

    ok = amp.ensure_amp(
        runner=runner,
        card_present=lambda: True,
        mpd=MPD(),
        sleep=lambda s: slept.append(s),
    )

    assert ok is True
    assert calls == ["stop", "play"]
    assert slept == [2]
    assert ["raspi-gpio", "set", "16", "op", "dh"] in runner.commands


def test_ensure_amp_not_playing_no_cycle() -> None:
    """Не играет — цикл MPD не трогаем, возвращаем False."""
    runner = FakeRunner(levels=[0, 0])

    class MPD:
        def status(self):
            return {"state": "pause"}

        def current(self):
            return {"file": "a.ogg"}

        def stop(self):
            raise AssertionError("stop не должен вызываться")

        def play(self):
            raise AssertionError("play не должен вызываться")

    assert amp.ensure_amp(runner=runner, card_present=lambda: True, mpd=MPD()) is False


def test_ensure_amp_playing_but_no_song_no_cycle() -> None:
    """``play`` без текущего трека — цикл не запускаем."""
    runner = FakeRunner(levels=[0, 0])

    class MPD:
        def status(self):
            return {"state": "play"}

        def current(self):
            return {}

        def stop(self):
            raise AssertionError("stop не должен вызываться")

        def play(self):
            raise AssertionError("play не должен вызываться")

    assert amp.ensure_amp(runner=runner, card_present=lambda: True, mpd=MPD()) is False


def test_ensure_amp_never_raises() -> None:
    """Любой сбой внутри → False, без исключения."""
    def bad_card():
        raise RuntimeError("boom")

    assert amp.ensure_amp(card_present=bad_card) is False


# --- поиск карты по ИМЕНИ (важно: карта может быть card1) -----------------

_CARDS = (
    "--- no soundcards ---\n"
    " 1 [sndrpigooglevoi]: RPi-simple - snd_rpi_googlevoicehat_soundcard\n"
)


def test_parse_card_index_by_name() -> None:
    assert amp.parse_card_index(_CARDS) == 1
    assert amp.parse_card_index(" 0 [PCH]: HDA Intel PCH\n") is None
    assert amp.parse_card_index("") is None


def test_card_index_by_name_reader() -> None:
    assert amp.card_index_by_name(reader=lambda: _CARDS) == 1
    assert amp.card_index_by_name(reader=lambda: " 0 [bcm2835]: x\n") is None


def test_card_index_by_name_reader_error_is_none() -> None:
    def boom():
        raise OSError("нет /proc")

    assert amp.card_index_by_name(reader=boom) is None
