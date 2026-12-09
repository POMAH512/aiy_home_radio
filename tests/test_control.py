"""Тесты управления: пауза только для плейлиста, дукинг бипа, consume всегда ON."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from radio import control as control_module
from radio import stations as station_catalog
from radio import tracklog as tracklog_mod
from radio.announcer import Announcer
from radio.audio.ducking import AnnouncingFlag, MusicPauser
from radio.audio.session import AudioSession
from radio.audio.stream import PcmStreamError
from radio.config import AudioConfig, Config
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
        self.deleted = []
        self.ops = []

    def status(self):
        return {"state": self._state}

    def volume(self):
        return self._volume

    def set_volume(self, value):
        self._volume = max(0, min(100, int(value)))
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

    def next(self):
        self.ops.append("next")
        if self._current in self._queue:
            index = self._queue.index(self._current)
            if index + 1 < len(self._queue):
                self._current = self._queue[index + 1]

    def delete_file(self, name):
        base = Path(str(name)).name
        self.deleted.append(base)
        self.ops.append(("delete_file", base))
        self._queue = [f for f in self._queue if Path(f).name != base]
        return True


class FakeTTS:
    """Заглушка TTS: фиксируем синтез/воспроизведение и режим дукинга."""

    def __init__(self) -> None:
        self.spoken = []
        self.ops = []
        self._last_text = None
        self.fail_synthesize = False
        self.ducks = 0

    #: Путь, который «синтезировала» заглушка.
    sample = Path("/tmp/tts-sample.mp3")

    def synthesize(self, text):
        if self.fail_synthesize:
            raise TTSError("сеть недоступна")
        self._last_text = text
        self.ops.append(("synthesize", text))
        return self.sample

    def ducked(self):
        """Считает ducking-контексты: сессия открывает его один раз на текст."""
        self.ducks += 1

        class _Duck:
            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

        return _Duck()

    def play_file(self, path, duck=False, volume=None, **kwargs):
        self.ops.append(("play_file", str(path)))
        self.spoken.append((self._last_text, duck, volume))


class FakeBeep:
    """Заглушка единого писка: фиксирует громкость ``play``."""

    def __init__(self) -> None:
        self.played = []
        self.stopped = 0

    def play(self, volume=None) -> None:
        self.played.append(volume)

    def stop(self) -> None:
        self.stopped += 1


def _controller() -> RadioController:
    ctrl = RadioController(Config())
    ctrl.mpd = FakeMPD()
    ctrl.tts = FakeTTS()
    # Пересобираем аудио-обвязку под подменённые MPD/TTS (в бою они не меняются).
    ctrl._pauser = MusicPauser(ctrl.mpd, lambda: ctrl.source)
    ctrl._announcer = AnnouncingFlag()
    ctrl._session = AudioSession(ctrl.tts, ctrl._pauser, ctrl._announcer)
    ctrl.announcer = Announcer(
        ctrl.config,
        ctrl.tts,
        ctrl.mpd,
        ctrl._session,
        label_provider=ctrl._current_source_label,
        beep=FakeBeep(),
    )
    return ctrl


# --- пауза MPD только для локального плейлиста ---------------------------

def test_pauser_skips_mpd_for_radio() -> None:
    """Для радио MPD НЕ ставим на паузу (ICY рвёт соединение)."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ran = []
    with ctrl._pauser:
        ran.append(True)
    assert ran == [True]
    assert ctrl.mpd.paused == 0 and ctrl.mpd.played == 0


def test_pauser_pauses_for_playlist() -> None:
    """Для плейлиста MPD ставится на паузу и возобновляется."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ran = []
    with ctrl._pauser:
        ran.append(True)
    assert ran == [True]
    assert ctrl.mpd.paused == 1 and ctrl.mpd.played == 1


def test_pauser_no_resume_when_not_playing() -> None:
    """Если MPD не играл - не ставим на паузу и не возобновляем."""
    ctrl = _controller()
    ctrl.mpd._state = "pause"
    ctrl.source = SOURCE_PLAYLIST
    with ctrl._pauser:
        pass
    assert ctrl.mpd.paused == 0 and ctrl.mpd.played == 0


# --- бип: единый писк поверх эфира ---------------------------------------

def test_beep_plays_without_pausing_radio() -> None:
    """Бип играет поверх эфира: MPD не паузим и не возобновляем."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.beep()
    assert ctrl.announcer.beep_service.played == [50]
    assert ctrl.mpd.paused == 0
    assert ctrl.mpd.played == 0


def test_beep_volume_follows_mpd() -> None:
    """Громкость писка - текущая громкость MPD (кламп 0..100)."""
    ctrl = _controller()
    ctrl.mpd._volume = 73
    ctrl.beep()
    assert ctrl.announcer.beep_service.played == [73]


def test_beep_file_is_ignored_with_warning(tmp_path, caplog) -> None:
    """``audio.beep_file`` не используется: только один warning при старте."""
    beep = tmp_path / "beep.mp3"
    beep.write_bytes(b"x")
    with caplog.at_level(logging.WARNING):
        RadioController(Config(audio=AudioConfig(beep_file=beep)))
    assert any("beep_file" in rec.message for rec in caplog.records)


def test_speak_does_not_pause_radio() -> None:
    """Объявление при радио дукает звук, но MPD не паузит."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.speak("Погода")
    # Ducking открывает сессия ОДИН раз на всё объявление; play_file идёт duck=False.
    assert ctrl.tts.spoken == [("Погода", False, 60)]
    assert ctrl.tts.ducks == 1
    assert ctrl.mpd.paused == 0


# --- громкость объявлений: текущая громкость MPD + headroom --------------

def test_speak_volume_is_current_plus_headroom() -> None:
    """Объявление играет на громкость MPD + announce_headroom, не на 100%."""
    ctrl = _controller()
    ctrl.mpd._volume = 50
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", False, 60)]


def test_speak_volume_clamped_to_announce_max() -> None:
    """Громкость объявления не превышает ``announce_max`` (дефолт 60)."""
    ctrl = _controller()
    ctrl.mpd._volume = 100
    ctrl.speak("Праздник")
    assert ctrl.tts.spoken == [("Праздник", False, 60)]


def test_speak_volume_announce_max_configurable() -> None:
    """``announce_max`` поднимает потолок громкости объявления."""
    ctrl = _controller()
    ctrl.config.audio.announce_max = 100
    ctrl.mpd._volume = 95
    ctrl.speak("Праздник")
    assert ctrl.tts.spoken == [("Праздник", False, 100)]


def test_speak_volume_headroom_configurable() -> None:
    """``announce_headroom`` настраивается."""
    ctrl = _controller()
    ctrl.config.audio.announce_headroom = 5
    ctrl.mpd._volume = 40
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", False, 45)]


def test_speak_volume_safe_default_when_mpd_volume_unknown() -> None:
    """MPD отдаёт -1 - безопасный дефолт 40 (``_safe_announce_volume``)."""
    ctrl = _controller()
    ctrl.mpd._volume = -1
    ctrl.speak("Погода")
    assert ctrl.tts.spoken == [("Погода", False, 40)]
    assert ctrl.announcer._safe_announce_volume() == 40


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


# --- «вперёд» в плейлисте из разных состояний MPD -------------------------

def test_next_from_stopped_plays_first_local() -> None:
    """MPD в ``stop``: не зовём ``next`` (он падает), играем первый локальный."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._state = "stop"
    ctrl.mpd._queue = ["a.ogg", "b.ogg"]

    ctrl.next()  # не должно бросить CommandError/OSError

    assert "next" not in ctrl.mpd.ops
    assert ("play_pos", 0) in ctrl.mpd.ops
    assert ctrl.mpd.current()["file"] == "a.ogg"
    assert ctrl.mpd.deleted == []


def test_next_from_stopped_empty_queue_is_noop() -> None:
    """MPD остановлен, очередь пуста: тихо ничего не играем и не падаем."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._state = "stop"
    ctrl.mpd._queue = []

    ctrl.next()

    assert ctrl.mpd.ops == []
    assert ctrl.mpd.deleted == []
    assert ctrl.mpd.current() == {}


def test_next_from_paused_resumes_playback() -> None:
    """MPD на паузе: ``next`` переключает трек, затем ``play`` реально включает звук."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._state = "pause"
    ctrl.mpd._queue = ["a.ogg", "b.ogg", "c.ogg"]
    ctrl.mpd._current = "a.ogg"

    ctrl.next()

    assert "next" in ctrl.mpd.ops
    assert "play" in ctrl.mpd.ops
    assert ctrl.mpd.ops.index("next") < ctrl.mpd.ops.index("play")
    assert ctrl.mpd.current()["file"] == "b.ogg"
    assert ctrl.mpd.deleted == ["a.ogg"]


def test_next_from_playing_keeps_old_behaviour() -> None:
    """MPD играет: прежнее поведение - ``next`` и удаление покинутого трека."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._state = "play"
    ctrl.mpd._queue = ["a.ogg", "b.ogg", "c.ogg"]
    ctrl.mpd._current = "a.ogg"

    ctrl.next()

    assert "next" in ctrl.mpd.ops
    assert "play" not in ctrl.mpd.ops
    assert ctrl.mpd.current()["file"] == "b.ogg"
    assert ctrl.mpd.deleted == ["a.ogg"]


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


# --- poll_track_change(): пометка работает для ЛЮБОГО источника ------------

def test_poll_track_change_notes_local_current_on_radio(monkeypatch) -> None:
    """Пока играет радио, оставшийся локальный текущий трек помечается проигранным."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "local.ogg"
    marked = []
    monkeypatch.setattr(
        tracklog_mod.library, "mark_played", lambda path, name: marked.append(name)
    )
    ctrl.poll_track_change()
    assert marked == ["local.ogg"]


def test_poll_track_change_stream_does_not_mark_or_clobber(monkeypatch) -> None:
    """Поток в такте НЕ пишется в историю и не сбивает ``last_marked``."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "https://rusradio.hostingradio.ru/rusradio96.aacp"
    ctrl.tracklog.last_marked = "keep.ogg"
    marked = []
    flushed = []
    monkeypatch.setattr(
        tracklog_mod.library, "mark_played", lambda path, name: marked.append(name)
    )
    monkeypatch.setattr(
        ctrl.tracklog, "flush_pending_deletes", lambda: flushed.append(True)
    )
    ctrl.poll_track_change()
    assert marked == []
    assert ctrl.tracklog.last_marked == "keep.ogg"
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

    def fake_play_file(path, duck=False, volume=None, **kwargs):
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
    """Пока играет объявление - ``is_announcing`` True, после - снова False."""
    ctrl = _controller()
    seen = []

    def fake_play_file(path, duck=False, volume=None, **kwargs):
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

    def fake_play_file(path, duck=False, volume=None, **kwargs):
        seen.append(ctrl.is_announcing())

    ctrl.tts.play_file = fake_play_file
    ctrl.play_sample(sample)

    assert seen == [True]
    assert ctrl.is_announcing() is False


def test_play_sample_uses_sample_volume_not_announce(tmp_path) -> None:
    """Сэмпл расписания играет с ``audio.sample_volume`` (40), а не announce-громкостью."""
    ctrl = _controller()
    ctrl.mpd._volume = 90  # _announce_volume дал бы 60
    sample = tmp_path / "ding.mp3"
    sample.write_bytes(b"x")

    ctrl.play_sample(sample)

    assert ctrl.tts.spoken == [(None, True, 40)]


def test_play_sample_volume_configurable_and_clamped(tmp_path) -> None:
    """``sample_volume`` настраивается и клампится в 0..100."""
    ctrl = _controller()
    ctrl.config.audio.sample_volume = 75
    sample = tmp_path / "ding.mp3"
    sample.write_bytes(b"x")
    ctrl.play_sample(sample)
    assert ctrl.tts.spoken[-1][2] == 75

    ctrl.config.audio.sample_volume = 250
    ctrl.play_sample(sample)
    assert ctrl.tts.spoken[-1][2] == 100


def test_actual_source_syncs_radio_flag_to_local_file() -> None:
    """Флаг radio, но MPD играет локальный файл → sync_source даёт playlist."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "local.ogg"

    assert ctrl.sync_source() == SOURCE_PLAYLIST
    assert ctrl.source == SOURCE_PLAYLIST


def test_toggle_after_sync_switches_radio_not_playlist() -> None:
    """После sync ложный radio-флаг не уводит toggle_source в плейлист."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "local.ogg"

    ctrl.toggle_source()

    assert any(
        isinstance(op, tuple) and op[0] == "play_stream" for op in ctrl.mpd.ops
    )
    assert ctrl.source == SOURCE_RADIO


def test_actual_source_syncs_playlist_flag_to_stream() -> None:
    """Флаг playlist, но MPD играет поток → sync_source даёт radio."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._current = "https://stream.example/radio"

    assert ctrl.sync_source() == SOURCE_RADIO
    assert ctrl.source == SOURCE_RADIO


def test_source_target_label_syncs_before_choice(monkeypatch) -> None:
    """Плейлист играет, флаг radio → цель всё равно «Радио <станция>»."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.mpd._current = "local.ogg"
    ctrl.station_id = station_catalog.STATIONS[1].id

    assert ctrl.source_target_label() == (
        "Радио %s" % station_catalog.STATIONS[1].name
    )
    assert ctrl.source == SOURCE_PLAYLIST


def test_poweroff_announces_via_announcer_then_calls_systemctl(monkeypatch) -> None:
    """Прощание - через Announcer (он берёт межпроцессный замок), затем systemctl."""
    ctrl = _controller()
    events = []

    monkeypatch.setattr(
        ctrl.announcer,
        "speak",
        lambda text: events.append(("speak", text)),
    )

    def fake_run(args, check=False, timeout=None):
        events.append(("run", list(args)))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(control_module.subprocess, "run", fake_run)

    ctrl.poweroff()

    assert events == [
        ("speak", "Выключаюсь"),
        ("run", ["sudo", "systemctl", "poweroff"]),
    ]


def test_speak_current_syncs_before_speaking(monkeypatch) -> None:
    """Поток играет, флаг playlist → speak_current говорит «Радио …»."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._current = "https://stream.example/radio"
    ctrl.station_id = station_catalog.STATIONS[0].id
    spoken = []
    monkeypatch.setattr(ctrl.announcer, "speak", spoken.append)

    ctrl.speak_current()

    assert spoken == ["Радио %s" % station_catalog.STATIONS[0].name]
    assert ctrl.source == SOURCE_RADIO


def test_play_station_failure_restores_factual_source() -> None:
    """play_stream упал → исключение наружу, source возвращён к playlist."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.mpd._current = "local.ogg"
    ctrl.station_id = station_catalog.STATIONS[0].id

    def boom(_url):
        raise RuntimeError("Could not resolve host")

    ctrl.mpd.play_stream = boom  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        ctrl.play_station(station_catalog.STATIONS[0].id)

    assert ctrl.source == SOURCE_PLAYLIST
    assert ctrl.mpd.current()["file"] == "local.ogg"


def test_actual_source_returns_flag_when_mpd_current_fails() -> None:
    """MPD недоступен - actual_source возвращает исходный флаг, не падает."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO

    def boom():
        raise RuntimeError("MPD недоступен")

    ctrl.mpd.current = boom  # type: ignore[method-assign]

    assert ctrl.actual_source() == SOURCE_RADIO


def test_source_target_label_from_radio_is_playlist() -> None:
    """Из радио toggle_source включит «Мой плейлист»."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    assert ctrl.source_target_label() == "Мой плейлист"


def test_source_target_label_from_playlist_names_current_station() -> None:
    """Из плейлиста - имя станции, которую реально выберет play_station()."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.station_id = station_catalog.STATIONS[1].id
    assert ctrl.source_target_label() == (
        "Радио %s" % station_catalog.STATIONS[1].name
    )


def test_source_target_label_playlist_falls_back_to_first_station() -> None:
    """Без валидного id play_station() берёт первую станцию - её и называем."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    ctrl.station_id = None
    assert ctrl.source_target_label() == (
        "Радио %s" % station_catalog.STATIONS[0].name
    )
    assert ctrl.station_id == station_catalog.STATIONS[0].id


def test_speak_current_radio_names_station(monkeypatch) -> None:
    """На радио speak_current говорит «Радио <название станции>»."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    ctrl.station_id = station_catalog.STATIONS[0].id
    spoken = []
    monkeypatch.setattr(ctrl.announcer, "speak", spoken.append)
    ctrl.speak_current()
    assert spoken == ["Радио %s" % station_catalog.STATIONS[0].name]


def test_speak_current_playlist_says_playlist(monkeypatch) -> None:
    """На плейлисте speak_current говорит «Плейлист»."""
    ctrl = _controller()
    ctrl.source = SOURCE_PLAYLIST
    spoken = []
    monkeypatch.setattr(ctrl.announcer, "speak", spoken.append)
    ctrl.speak_current()
    assert spoken == ["Плейлист"]


def test_speak_current_radio_without_station_says_radio(monkeypatch) -> None:
    """Станция не определена - короткое «Радио» без имени."""
    ctrl = _controller()
    ctrl.source = SOURCE_RADIO
    monkeypatch.setattr(ctrl, "current_station", lambda: None)
    spoken = []
    monkeypatch.setattr(ctrl.announcer, "speak", spoken.append)
    ctrl.speak_current()
    assert spoken == ["Радио"]


def test_play_sample_missing_file_is_not_announcing(tmp_path) -> None:
    """Отсутствующий образец - не объявление, флаг не поднимается."""
    ctrl = _controller()
    ctrl.play_sample(tmp_path / "нет-такого.mp3")
    assert ctrl.is_announcing() is False


def test_volume_step_rounds_up_to_step_grid() -> None:
    """Некруглая громкость (17) + шаг 5 → 20, а не 22 (фраза из кеша)."""
    ctrl = _controller()
    ctrl.mpd._volume = 17
    assert ctrl.volume_step(5) == 20
    assert ctrl.mpd.volume() == 20


def test_volume_step_rounds_down_to_step_grid() -> None:
    """Некруглая громкость (17) − шаг 5 → 15."""
    ctrl = _controller()
    ctrl.mpd._volume = 17
    assert ctrl.volume_step(-5) == 15
    assert ctrl.mpd.volume() == 15


def test_volume_step_on_grid_keeps_exact_step() -> None:
    """На сетке шаг сохраняется без округления: 20 +5 → 25."""
    ctrl = _controller()
    ctrl.mpd._volume = 20
    assert ctrl.volume_step(5) == 25


def test_volume_step_clamps_at_limit() -> None:
    """За верхней границей остаётся максимум."""
    ctrl = _controller()
    ctrl.mpd._volume = 98
    assert ctrl.volume_step(5) == 100


class _BrokenTTS(FakeTTS):
    """TTS, у которого аудио-слой падает не-TTSError'ом."""

    def synthesize(self, text):
        raise PcmStreamError("pacat умер")


def test_speak_swallows_pcm_stream_error(caplog) -> None:
    """PcmStreamError не выходит в вызывающий поток - только warning."""
    ctrl = _controller()
    ctrl.tts = _BrokenTTS()
    # Сессия и сервис держат ссылку на плеер: пересобираем под сломанный TTS.
    ctrl._session = AudioSession(ctrl.tts, ctrl._pauser, ctrl._announcer)
    ctrl.announcer.tts = ctrl.tts
    ctrl.announcer.session = ctrl._session

    with caplog.at_level(logging.WARNING):
        ctrl.speak("Громкость 50")  # не должно бросить

    assert any("Озвучка не удалась" in r.getMessage() for r in caplog.records)


def test_beep_skipped_while_announcing() -> None:
    """control.beep не запускает писк во время объявления (один pacat)."""
    ctrl = _controller()
    with ctrl._announcer:
        ctrl.beep()
    assert ctrl.announcer.beep_service.played == []
