"""Тесты управления: пауза только для плейлиста, дукинг бипа, consume(False)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from radio.config import Config
from radio.control import SOURCE_PLAYLIST, SOURCE_RADIO, RadioController
from radio.tts import TTSError


class FakeMPD:
    """Заглушка MPDController: состояние, пауза/плей и порядок операций."""

    def __init__(self, state: str = "play") -> None:
        self._state = state
        self._volume = 50
        self.paused = 0
        self.played = 0
        self.consumed = []
        self.ops = []

    def status(self):
        return {"state": self._state}

    def volume(self):
        return self._volume

    def pause(self):
        self.paused += 1
        self._state = "pause"
        self.ops.append("pause")

    def play(self):
        self.played += 1
        self._state = "play"
        self.ops.append("play")

    def consume(self, enabled):
        self.consumed.append(bool(enabled))
        self.ops.append(("consume", bool(enabled)))

    def play_stream(self, url):
        self.ops.append(("play_stream", url))


class FakeTTS:
    """Заглушка TTS: фиксируем синтез/воспроизведение и режим дукинга."""

    def __init__(self, beep_file=None) -> None:
        self.audio = SimpleNamespace(beep_file=beep_file)
        self.beeps = []
        self.spoken = []
        self.ops = []
        self._last_text = None
        self.fail_synthesize = False

    #: Путь, который «синтезировала» заглушка.
    sample = Path("/tmp/tts-sample.mp3")

    def play_beep(self, duck: bool = False):
        self.beeps.append(duck)

    def synthesize(self, text):
        if self.fail_synthesize:
            raise TTSError("сеть недоступна")
        self._last_text = text
        self.ops.append(("synthesize", text))
        return self.sample

    def play_file(self, path, duck=False, volume=None):
        self.ops.append(("play_file", str(path)))
        self.spoken.append((self._last_text, duck, volume))

    def speak(self, text, duck: bool = True, volume=None):
        self.spoken.append((text, duck, volume))


def _controller() -> RadioController:
    ctrl = RadioController(Config())
    ctrl.mpd = FakeMPD()
    ctrl.tts = FakeTTS()
    return ctrl


# --- пауза MPD только для локального плейлиста ---------------------------

def test_with_pause_skips_mpd_for_radio() -> None:
    """Для радио MPD НЕ ставим на паузу (ICY рвёт соединение)."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ran = []
    ctrl._with_pause(lambda: ran.append(True))
    assert ran == [True]
    assert ctrl.mpd.paused == 0 and ctrl.mpd.played == 0


def test_with_pause_pauses_for_playlist() -> None:
    """Для плейлиста MPD ставится на паузу и возобновляется."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ran = []
    ctrl._with_pause(lambda: ran.append(True))
    assert ran == [True]
    assert ctrl.mpd.paused == 1 and ctrl.mpd.played == 1


def test_with_pause_no_resume_when_not_playing() -> None:
    """Если MPD не играл — не ставим на паузу и не возобновляем."""
    ctrl = _controller()
    ctrl.mpd._state = "pause"
    ctrl.source = SOURCE_PLAYLIST
    ctrl._with_pause(lambda: None)
    assert ctrl.mpd.paused == 0 and ctrl.mpd.played == 0


# --- бип: дукинг без паузы MPD -------------------------------------------

def test_beep_ducks_without_pausing_radio(tmp_path) -> None:
    """Бип при живом радио идёт через PulseAudio-дукинг, MPD не паузим."""
    beep = tmp_path / "beep.mp3"
    beep.write_bytes(b"x")
    ctrl = _controller()
    ctrl.tts = FakeTTS(beep_file=beep)
    ctrl.source = SOURCE_RADIO
    ctrl.beep()
    assert ctrl.tts.beeps == [True]  # duck=True
    assert ctrl.mpd.paused == 0
    assert ctrl.mpd.played == 0


def test_beep_noop_without_file() -> None:
    """Нет файла бипа — тихо ничего не делаем."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.beep()
    assert ctrl.tts.beeps == []


def test_speak_does_not_pause_radio() -> None:
    """Объявление при радио дукает звук, но MPD не паузит."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", True, 60)]
    assert ctrl.mpd.paused == 0


# --- громкость объявлений: текущая громкость MPD + headroom --------------

def test_speak_volume_is_current_plus_headroom() -> None:
    """Объявление играет на громкость MPD + announce_headroom, не на 100%."""
    ctrl = _controller()
    ctrl.mpd._volume = 50
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", True, 60)]


def test_speak_volume_clamped_to_100() -> None:
    """Слишком высокая громкость MPD не даёт объявлению превысить 100%."""
    ctrl = _controller()
    ctrl.mpd._volume = 95
    ctrl.speak("Праздник")
    assert ctrl.tts.spoken == [("Праздник", True, 100)]


def test_speak_volume_headroom_configurable() -> None:
    """``announce_headroom`` настраивается."""
    ctrl = _controller()
    ctrl.config.audio.announce_headroom = 5
    ctrl.mpd._volume = 40
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", True, 45)]


def test_speak_volume_none_when_mpd_volume_unknown() -> None:
    """MPD отдаёт -1 (нет микшера) — громкость объявления не задаём."""
    ctrl = _controller()
    ctrl.mpd._volume = -1
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", True, None)]


# --- consume сбрасывается при включении станции --------------------------

def test_play_station_disables_consume() -> None:
    """play_station выключает consume и играет ПОТОК, не стирая очередь."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST  # consume мог остаться включённым
    ctrl.play_station()
    assert ctrl.mpd.consumed and ctrl.mpd.consumed[0] is False
    assert ctrl.mpd.ops[0] == ("consume", False)
    assert ctrl.mpd.ops[1][0] == "play_stream"
    assert ctrl.mpd.ops[1][1]  # url станции передан
    assert ctrl.source == SOURCE_RADIO


def test_next_in_radio_plays_station() -> None:
    """«Вперёд» на радио переключает станцию через play_stream (очередь не стираем)."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.next()
    assert any(
        isinstance(op, tuple) and op[0] == "play_stream" for op in ctrl.mpd.ops
    )
    assert ctrl.mpd.consumed and ctrl.mpd.consumed[0] is False


# --- порядок объявления: синтез ДО паузы/дукинга -------------------------

def test_speak_synthesizes_before_pausing_playlist() -> None:
    """Синтез идёт ДО паузы: пока gTTS работает, музыка играет (нет тишины).

    Для «Моего плейлиста» MPD ставится на паузу только на время
    воспроизведения, т.е. уже ПОСЛЕ того, как сэмпл готов.
    """
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    order = []

    def fake_synthesize(text):
        # На момент синтеза MPD ещё играет (паузы не было).
        order.append(("synthesize", ctrl.mpd.paused))
        return FakeTTS.sample

    def fake_play_file(path, duck=False, volume=None):
        order.append(("play_file", ctrl.mpd.paused))

    ctrl.tts.synthesize = fake_synthesize
    ctrl.tts.play_file = fake_play_file
    ctrl.speak("Погода")

    assert order == [("synthesize", 0), ("play_file", 1)]
    assert ctrl.mpd.paused == 1 and ctrl.mpd.played == 1


def test_speak_synthesis_failure_leaves_music_untouched() -> None:
    """Сбой синтеза: музыка не паузится и не дукается, ошибка не летит наружу."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.tts.fail_synthesize = True

    ctrl.speak("Погода")  # не должно бросить исключение

    assert ctrl.mpd.paused == 0
    assert ctrl.mpd.played == 0
    assert ctrl.tts.spoken == []  # воспроизведения не было

