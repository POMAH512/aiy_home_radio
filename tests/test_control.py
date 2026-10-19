"""Тесты управления: пауза только для плейлиста, дукинг бипа, consume всегда ON."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

from radio import control as control_mod
from radio import stations as station_catalog
from radio.config import Config
from radio.control import SOURCE_PLAYLIST, SOURCE_RADIO, RadioController
from radio.tts import TTSError


class FakeMPD:
    """Заглушка MPDController: состояние, пауза/плей и порядок операций."""

    def __init__(self, state: str = "play") -> None:
        self._state = state
        self._volume = 50
        self._current = ""
        self._queue = []
        self.paused = 0
        self.played = 0
        self.consumed = []
        self.ops = []

    def status(self):
        return {"state": self._state}

    def volume(self):
        return self._volume

    def current(self):
        return {"file": self._current} if self._current else {}

    def queue(self):
        return [{"file": name, "pos": i} for i, name in enumerate(self._queue)]

    def locked(self, timeout=None):
        return contextlib.nullcontext()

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

    def purge_streams(self):
        self.ops.append("purge_streams")
        return 0

    def play_pos(self, pos):
        self._current = self._queue[pos]
        self.ops.append(("play_pos", pos))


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


# --- consume всегда включён (rpi держит его ON) ---------------------------

def test_play_station_enables_consume() -> None:
    """play_station ВКЛЮЧАЕТ consume и играет ПОТОК, не стирая очередь.

    Выключать нельзя: проигранные локальные треки иначе навсегда застревают в
    живой очереди (волна «Мой плейлист» замирает).
    """
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST  # переключаемся с плейлиста на радио
    ctrl.mpd._queue = ["a.ogg", "b.ogg", "c.ogg"]  # буфер list_target
    ctrl.play_station()
    assert ctrl.mpd.consumed and ctrl.mpd.consumed[0] is True
    assert False not in ctrl.mpd.consumed  # НИКОГДА не выключаем
    assert ctrl.mpd.ops[0] == ("consume", True)
    assert ctrl.mpd.ops[1][0] == "play_stream"
    assert ctrl.mpd.ops[1][1]  # url станции передан
    assert ctrl.source == SOURCE_RADIO
    # Регрессия застоя: локальные треки в очереди, но consume всё ещё ON.
    assert ctrl.mpd.consumed[-1] is True


def test_next_in_radio_plays_station() -> None:
    """«Вперёд» на радио переключает станцию через play_stream (очередь не стираем)."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.next()
    assert any(
        isinstance(op, tuple) and op[0] == "play_stream" for op in ctrl.mpd.ops
    )
    assert ctrl.mpd.consumed and ctrl.mpd.consumed[0] is True
    assert False not in ctrl.mpd.consumed


def test_prev_orders_radio_is_prev_station() -> None:
    """«Назад» на радио переключает на предыдущую станцию каталога."""
    assert station_catalog.STATIONS  # каталог не пуст
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.station_id = station_catalog.STATIONS[0].id

    ctrl.prev()

    assert ctrl.station_id == station_catalog.STATIONS[-1].id
    assert any(
        isinstance(op, tuple) and op[0] == "play_stream" for op in ctrl.mpd.ops
    )


def test_begin_playlist_sets_source_and_enables_consume() -> None:
    """begin_playlist переводит источник в плейлист и включает consume."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.begin_playlist()
    assert ctrl.source == SOURCE_PLAYLIST
    assert ctrl.mpd.consumed == [True]


def test_play_playlist_enables_consume() -> None:
    """play_playlist() без имени (первый локальный) включает consume."""
    ctrl = _controller()
    ctrl.mpd._queue = ["a.ogg", "b.ogg"]
    ctrl.play_playlist()
    assert ctrl.source == SOURCE_PLAYLIST
    assert ctrl.mpd.consumed == [True]
    assert "purge_streams" in ctrl.mpd.ops


def test_play_playlist_named_enables_consume(monkeypatch) -> None:
    """play_playlist(name) тоже включает consume (до перевода трека)."""
    ctrl = _controller()
    monkeypatch.setattr(ctrl, "_play_named_local", lambda name: None)
    ctrl.play_playlist("a.ogg")
    assert ctrl.source == SOURCE_PLAYLIST
    assert ctrl.mpd.consumed == [True]
    assert "purge_streams" in ctrl.mpd.ops


def test_apply_consume_swallows_errors() -> None:
    """Сбой MPD при включении consume не летит наружу."""
    ctrl = _controller()

    def boom(enabled):
        raise RuntimeError("MPD недоступен")

    ctrl.mpd.consume = boom
    ctrl._apply_consume()  # не должно бросить


# --- status(): note_current работает для ЛЮБОГО источника -----------------

def test_status_notes_local_current_on_radio(monkeypatch) -> None:
    """Пока играет радио, оставшийся локальный текущий трек помечается проигранным."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "local.ogg"
    marked = []
    monkeypatch.setattr(
        control_mod.library, "mark_played", lambda path, name: marked.append(name)
    )
    ctrl.status()
    assert marked == ["local.ogg"]


def test_status_stream_does_not_mark_or_clobber(monkeypatch) -> None:
    """Поток в статусе НЕ пишется в историю и не сбивает ``_last_marked``."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "https://rusradio.hostingradio.ru/rusradio96.aacp"
    ctrl._last_marked = "keep.ogg"
    marked = []
    flushed = []
    monkeypatch.setattr(
        control_mod.library, "mark_played", lambda path, name: marked.append(name)
    )
    monkeypatch.setattr(ctrl, "flush_pending_deletes", lambda: flushed.append(True))
    ctrl.status()
    assert marked == []
    assert ctrl._last_marked == "keep.ogg"
    assert flushed == [True]  # отложенные удаления всё равно пробуем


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


# --- флаг объявления для LED radio-gpio ----------------------------------

def test_is_announcing_false_by_default() -> None:
    """В покое объявление не активно."""
    ctrl = _controller()
    assert ctrl.is_announcing() is False


def test_is_announcing_true_during_speak_and_resets() -> None:
    """Пока играет объявление — ``is_announcing`` True, после — снова False."""
    ctrl = _controller()
    seen = []

    def fake_play_file(path, duck=False, volume=None):
        seen.append(ctrl.is_announcing())

    ctrl.tts.play_file = fake_play_file
    ctrl.speak("Погода")

    assert seen == [True]
    assert ctrl.is_announcing() is False


def test_is_announcing_true_during_synthesis() -> None:
    """Флаг поднимается уже на синтезе (LED загорается, пока gTTS работает)."""
    ctrl = _controller()
    seen = {"during": None}

    def fake_synthesize(text):
        seen["during"] = ctrl.is_announcing()
        return FakeTTS.sample

    ctrl.tts.synthesize = fake_synthesize
    ctrl.speak("Погода")

    assert seen["during"] is True


def test_is_announcing_resets_after_synthesis_failure() -> None:
    """Сбой синтеза не оставляет флаг объявления поднятым."""
    ctrl = _controller()
    ctrl.tts.fail_synthesize = True
    ctrl.speak("Погода")
    assert ctrl.is_announcing() is False


def test_is_announcing_true_during_play_sample(tmp_path) -> None:
    """Образец расписания тоже помечается как объявление."""
    ctrl = _controller()
    sample = tmp_path / "ding.mp3"
    sample.write_bytes(b"x")
    seen = []

    def fake_play_file(path, duck=False, volume=None):
        seen.append(ctrl.is_announcing())

    ctrl.tts.play_file = fake_play_file
    ctrl.play_sample(sample)

    assert seen == [True]
    assert ctrl.is_announcing() is False


def test_play_sample_missing_file_is_not_announcing(tmp_path) -> None:
    """Отсутствующий образец — не объявление, флаг не поднимается."""
    ctrl = _controller()
    ctrl.play_sample(tmp_path / "нет-такого.mp3")
    assert ctrl.is_announcing() is False

