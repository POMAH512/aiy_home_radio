"""Тесты долгоживущего топ-ап воркера (без сети и без зависаний)."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from types import SimpleNamespace

from radio import wave_worker as ww
from radio.scheduler import ScheduleEntry, Scheduler
from radio.wave_worker import WaveSyncWorker
from radio.workers import Workers


class FakeWave:
    """Заглушка WaveState: ``is_pending`` без обращения к диску."""

    def __init__(self, pending: bool = False) -> None:
        self._pending = pending

    def is_pending(self) -> bool:
        return self._pending


class RecordingFetcher:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _cfg(
    list_target: int = 3,
    poll_interval: float = 30.0,
    enabled: bool = True,
    *,
    schedule_interval: float = 10.0,
    amp_interval: float = 30.0,
    consume_interval: float = 30.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        autoplay=SimpleNamespace(
            enabled=enabled,
            list_target=list_target,
            poll_interval=poll_interval,
            schedule_interval=schedule_interval,
            amp_interval=amp_interval,
            consume_interval=consume_interval,
            wave_stall_seconds=120.0,
        ),
        youtubot=SimpleNamespace(),
        net=SimpleNamespace(),
    )


def test_kick_is_non_blocking_and_single_instance(monkeypatch) -> None:
    """``kick`` не блокирует, а повторные вызовы не запускают второй такт."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    started = threading.Event()
    release = threading.Event()
    calls = {"factory": 0}

    def tick_fn(cfg, wave, fetcher, queue, list_target):
        started.set()
        release.wait(timeout=5)
        return {"added": ["a.ogg"]}

    def factory():
        calls["factory"] += 1
        return RecordingFetcher()

    worker = WaveSyncWorker(
        _cfg(), FakeWave(), object(), fetcher_factory=factory, tick_fn=tick_fn
    )

    first = worker.kick()  # должен вернуться немедленно, такт ещё заблокирован
    assert first["running"] is True
    assert started.wait(timeout=2)
    assert not release.is_set()

    second = worker.kick()  # такт уже идёт — второй не стартует
    assert second["running"] is True
    assert calls["factory"] == 1

    release.set()
    result = worker.wait_idle(timeout=5)
    assert result["running"] is False
    assert result["added"] == ["a.ogg"]
    assert calls["factory"] == 1

    worker.stop()
    worker.join(timeout=5)
    thread = worker._thread
    assert thread is not None and not thread.is_alive()


def test_worker_renices(monkeypatch) -> None:
    """Каждый цикл понижает приоритет (``os.nice``); ошибки не критичны."""
    levels = []
    done = threading.Event()

    def note(level=None):
        levels.append(level or ww.NICE_LEVEL)
        if len(levels) >= 4:
            done.set()

    monkeypatch.setattr(ww, "_renice", note)
    worker = WaveSyncWorker(
        _cfg(), FakeWave(), object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda cfg, wave, fetcher, queue, target: {"added": []},
    )
    worker.start()
    assert done.wait(2)
    assert set(levels) == {ww.NICE_LEVEL}
    assert len(levels) == 4  # все четыре цикла
    worker.stop()
    worker.join(timeout=5)


def test_schedule_tick_polls_track_change_before_top_up(monkeypatch) -> None:
    """Историю треков ведёт такт расписания, сетевой такт делает добор."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    order = []
    queue = SimpleNamespace(
        poll_track_change=lambda: order.append("poll"),
        source="radio",
    )

    def tick_fn(cfg, wave, fetcher, q, target):
        order.append("top_up")
        return {"added": []}

    worker = WaveSyncWorker(
        _cfg(),
        FakeWave(),
        queue,
        fetcher_factory=RecordingFetcher,
        tick_fn=tick_fn,
    )
    worker._schedule_once()  # история — в такте расписания
    worker._network_once()  # сетевой такт — только добор
    assert order == ["poll", "top_up"]
    assert worker.snapshot()["running"] is False


def test_worker_swallows_errors(monkeypatch) -> None:
    """Ошибка такта не вылетает наружу и фиксируется в снимке."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)

    def boom(cfg, wave, fetcher, queue, target):
        raise RuntimeError("SFTP недоступен")

    worker = WaveSyncWorker(
        _cfg(), FakeWave(), object(), fetcher_factory=RecordingFetcher, tick_fn=boom
    )
    worker.kick()
    result = worker.wait_idle(timeout=5)
    assert result["running"] is False
    assert result["error"] == "SFTP недоступен"
    assert result["added"] == []
    worker.stop()
    worker.join(timeout=5)


def test_disabled_worker_does_not_start(monkeypatch) -> None:
    """При ``autoplay.enabled=false`` поток не стартует, ``kick`` — no-op."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    worker = WaveSyncWorker(
        _cfg(enabled=False), FakeWave(), object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda cfg, wave, fetcher, queue, target: {"added": ["x.ogg"]},
    )
    snapshot = worker.kick()
    assert snapshot["running"] is False
    assert worker._thread is None


def test_worker_runs_autoplay_after_topup(monkeypatch) -> None:
    """Каждый такт: сначала добор очереди, затем автопродление."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    order = []

    class FakeAutoplay:
        def tick(self, fetcher=None):
            order.append("autoplay")

    def tick_fn(cfg, wave, fetcher, queue, target):
        order.append("topup")
        return {"added": []}

    worker = WaveSyncWorker(
        _cfg(), FakeWave(), object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=tick_fn,
        autoplay=FakeAutoplay(),
    )
    worker.kick()
    worker.wait_idle(timeout=5)
    assert order == ["topup", "autoplay"]
    worker.stop()
    worker.join(timeout=5)


def test_worker_ensures_amp_when_playing(monkeypatch) -> None:
    """Такт страховки при живом MPD проверяет/включает усилитель voiceHAT."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    calls = []

    class PlayingMPD:
        def status(self):
            return {"state": "play"}

    class Controller:
        mpd = PlayingMPD()

    monkeypatch.setattr(ww.amp, "read_amp_level", lambda pin=16: 0)
    monkeypatch.setattr(ww.amp, "ensure_amp", lambda pin=16, mpd=None: calls.append(pin))

    worker = WaveSyncWorker(
        _cfg(), FakeWave(), Controller(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
    )
    worker._amp_once()

    assert calls == [16]  # cfg без gpio -> дефолтный пин 16


def test_worker_skips_amp_when_not_playing(monkeypatch) -> None:
    """Если MPD не играет — усилитель не трогаем (без subprocess)."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    calls = []

    class StoppedMPD:
        def status(self):
            return {"state": "stop"}

    class Controller:
        mpd = StoppedMPD()

    monkeypatch.setattr(ww.amp, "read_amp_level", lambda pin=16: 0)
    monkeypatch.setattr(ww.amp, "ensure_amp", lambda pin=16, mpd=None: calls.append(pin))

    worker = WaveSyncWorker(
        _cfg(), FakeWave(), Controller(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
    )
    worker._amp_once()

    assert calls == []


# --- расписание объявлений ------------------------------------------------

class RecordingController:
    """Заглушка :class:`RadioController`: пишет озвучку и образцы."""

    def __init__(self) -> None:
        self.mpd = None
        self.spoken = []
        self.samples = []

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def play_sample(self, path) -> None:
        self.samples.append(path)


class ScriptedScheduler:
    """Отдаёт заранее заданные порции событий (по одному ``poll`` на порцию)."""

    def __init__(self, batches) -> None:
        self._batches = [list(batch) for batch in batches]

    def poll(self, now=None):
        if self._batches:
            return self._batches.pop(0)
        return []


class MutableNowScheduler(Scheduler):
    """Реальный :class:`Scheduler` с управляемым «сейчас» (для дедупа по дню)."""

    def __init__(self, entries, now: datetime) -> None:
        super().__init__(entries, cooldown=0.0, clock=lambda: 0.0)
        self.now = now

    def poll(self, now=None):
        return super().poll(now or self.now)


def _sched_cfg(tmp_path) -> SimpleNamespace:
    """Конфиг с путями расписания/образцов и блоком погоды."""
    return SimpleNamespace(
        autoplay=SimpleNamespace(
            enabled=True,
            list_target=3,
            poll_interval=30.0,
            schedule_interval=10.0,
            amp_interval=30.0,
            consume_interval=30.0,
            catch_up_minutes=15,
        ),
        youtubot=SimpleNamespace(),
        net=SimpleNamespace(),
        weather=SimpleNamespace(),
        paths=SimpleNamespace(
            schedule_file=tmp_path / "schedule.txt",
            sounds_dir=tmp_path / "sounds",
            holiday_file=tmp_path / "holidays.txt",
            birthday_file=tmp_path / "birthdays.txt",
        ),
    )


def _sched_worker(cfg, queue, *, scheduler=None, autoplay=None, schedule_path=None):
    """Воркер с расписанием и безопасным тактом (без сети/MPD)."""
    return WaveSyncWorker(
        cfg,
        FakeWave(),
        queue,
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
        autoplay=autoplay,
        scheduler=scheduler,
        schedule_path=schedule_path,
    )


def test_tick_dispatches_weather(monkeypatch, tmp_path) -> None:
    """Назревшее событие-погода озвучивается через очередь."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "Погода: ясно")
    queue = RecordingController()
    worker = _sched_worker(
        _sched_cfg(tmp_path),
        queue,
        scheduler=ScriptedScheduler([[ScheduleEntry("08:00", "weather")]]),
    )
    worker._schedule_once()
    assert queue.spoken == ["Погода: ясно"]
    assert queue.samples == []


def test_tick_dispatches_holiday(monkeypatch, tmp_path) -> None:
    """Назревшее событие-праздник озвучивается через очередь."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    monkeypatch.setattr(ww, "get_holiday_text", lambda h, b: "Сегодня праздник")
    queue = RecordingController()
    worker = _sched_worker(
        _sched_cfg(tmp_path),
        queue,
        scheduler=ScriptedScheduler([[ScheduleEntry("08:35", "holyday")]]),
    )
    worker._schedule_once()
    assert queue.spoken == ["Сегодня праздник"]


def test_tick_skips_empty_text(monkeypatch, tmp_path) -> None:
    """Пустой текст объявления (погода/праздник) — пропуск, без озвучки."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "")
    monkeypatch.setattr(ww, "get_holiday_text", lambda h, b: "")
    queue = RecordingController()
    worker = _sched_worker(
        _sched_cfg(tmp_path),
        queue,
        scheduler=ScriptedScheduler(
            [[ScheduleEntry("08:00", "weather"), ScheduleEntry("08:01", "holiday")]]
        ),
    )
    worker._schedule_once()
    assert queue.spoken == []


def test_tick_dispatches_sample(monkeypatch, tmp_path) -> None:
    """Действие-имя файла играется как образец объявления."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    cfg = _sched_cfg(tmp_path)
    cfg.paths.sounds_dir.mkdir()
    (cfg.paths.sounds_dir / "08.mp3").write_text("", encoding="utf-8")
    queue = RecordingController()
    worker = _sched_worker(
        cfg, queue, scheduler=ScriptedScheduler([[ScheduleEntry("08:00", "08.mp3")]])
    )
    worker._schedule_once()
    assert queue.samples == [cfg.paths.sounds_dir / "08.mp3"]
    assert queue.spoken == []


def test_work_groups_are_independent(monkeypatch, tmp_path) -> None:
    """Работы разведены: расписание, сеть, усилитель, consume — свои такты."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "Погода")
    order = []

    class FakeAutoplay:
        def tick(self, fetcher=None):
            order.append("autoplay")

    class OrderScheduler(ScriptedScheduler):
        def poll(self, now=None):
            order.append("schedule")
            return super().poll(now)

    queue = RecordingController()
    worker = WaveSyncWorker(
        _sched_cfg(tmp_path),
        FakeWave(),
        queue,
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: (order.append("topup") or {"added": []}),
        autoplay=FakeAutoplay(),
        scheduler=OrderScheduler([[ScheduleEntry("08:00", "weather")]]),
    )
    monkeypatch.setattr(worker, "_ensure_amp", lambda: order.append("amp"))
    monkeypatch.setattr(worker, "_reassert_consume", lambda: order.append("consume"))

    worker._schedule_once()
    assert order == ["schedule"]  # сеть/усилитель не участвуют
    worker._network_once()
    assert order == ["schedule", "topup", "autoplay"]
    worker._amp_once()
    worker._maintenance_once()
    assert order == ["schedule", "topup", "autoplay", "amp", "consume"]
    assert queue.spoken == ["Погода"]


def test_failed_playback_retried_within_window_only(monkeypatch, tmp_path) -> None:
    """Сбой speak не ставит флаг: в окне повтор, вне окна — уже нет."""
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "Погода")
    queue = RecordingController()
    calls = []

    def flaky_speak(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("gTTS недоступен")
        queue.spoken.append(text)

    monkeypatch.setattr(queue, "speak", flaky_speak)
    scheduler = MutableNowScheduler(
        [ScheduleEntry("08:00", "weather")], datetime(2026, 10, 17, 8, 5, 0)
    )
    worker = _sched_worker(_sched_cfg(tmp_path), queue, scheduler=scheduler)

    worker._dispatch_schedule()  # сбой: очередь пуста, отметки нет
    assert queue.spoken == []

    scheduler.now = datetime(2026, 10, 17, 8, 6, 0)  # внутри окна — повтор
    worker._dispatch_schedule()
    assert queue.spoken == ["Погода"]

    scheduler.now = datetime(2026, 10, 17, 8, 40, 0)  # вне окна — не повторяем
    worker._dispatch_schedule()
    assert queue.spoken == ["Погода"]
    assert len(calls) == 2


def test_entry_fires_at_most_once_per_day(monkeypatch, tmp_path) -> None:
    """Событие срабатывает не более одного раза в сутки (дедуп Scheduler)."""
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "Погода")
    queue = RecordingController()
    scheduler = MutableNowScheduler(
        [ScheduleEntry("08:00", "weather")], datetime(2026, 10, 17, 8, 0, 0)
    )
    worker = _sched_worker(_sched_cfg(tmp_path), queue, scheduler=scheduler)

    worker._dispatch_schedule()
    worker._dispatch_schedule()  # тот же день — повторно не срабатывает
    assert queue.spoken == ["Погода"]

    scheduler.now = datetime(2026, 10, 18, 8, 0, 0)  # следующий день — снова можно
    worker._dispatch_schedule()
    assert queue.spoken == ["Погода", "Погода"]


def test_missing_schedule_file_is_noop(tmp_path) -> None:
    """Нет файла расписания — диспетчер молча ничего не делает."""
    queue = RecordingController()
    worker = _sched_worker(
        _sched_cfg(tmp_path), queue, schedule_path=tmp_path / "absent.txt"
    )
    worker._dispatch_schedule()
    assert queue.spoken == []
    assert queue.samples == []


def test_empty_schedule_file_is_noop(tmp_path) -> None:
    """Пустой файл расписания — событий нет, диспетчер не падает."""
    path = tmp_path / "schedule.txt"
    path.write_text("", encoding="utf-8")
    queue = RecordingController()
    worker = _sched_worker(_sched_cfg(tmp_path), queue, schedule_path=path)
    worker._dispatch_schedule()
    assert queue.spoken == []
    assert queue.samples == []


def test_schedule_reparsed_when_file_changes(tmp_path) -> None:
    """Правка файла (mtime/size) пересобирает планировщик без перезапуска."""
    path = tmp_path / "schedule.txt"
    path.write_text("08:00\nweather\n", encoding="utf-8")
    cfg = _sched_cfg(tmp_path)
    cfg.paths.schedule_file = path
    queue = RecordingController()
    worker = _sched_worker(cfg, queue)  # без инъекции -> берёт cfg.paths.schedule_file

    first = worker._get_scheduler()
    assert worker._get_scheduler() is first  # без изменений — тот же объект

    path.write_text("08:00\nweather\n09:00\nxvatit.mp3\n", encoding="utf-8")
    second = worker._get_scheduler()
    assert second is not first
    assert [(e.time_str, e.action) for e in second.entries] == [
        ("08:00", "weather"),
        ("09:00", "xvatit.mp3"),
    ]


def test_raising_dispatcher_does_not_break_tick(monkeypatch, tmp_path) -> None:
    """Исключение в диспетчере не ломает такт и остальные работы."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    order = []

    class FakeAutoplay:
        def tick(self, fetcher=None):
            order.append("autoplay")

    worker = _sched_worker(
        _sched_cfg(tmp_path), RecordingController(), autoplay=FakeAutoplay()
    )
    monkeypatch.setattr(
        worker,
        "_dispatch_schedule",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(worker, "_ensure_amp", lambda: order.append("amp"))

    worker._schedule_once()  # не должно бросить наружу
    worker._network_once()  # сеть живёт своим циклом
    worker._amp_once()

    snapshot = worker.snapshot()
    assert snapshot["running"] is False
    assert snapshot["error"] is None
    assert order == ["autoplay", "amp"]


def test_failing_entry_does_not_stop_others(monkeypatch, tmp_path) -> None:
    """Сбой одного события не мешает обработать следующее."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)

    def boom(cfg):
        raise RuntimeError("нет сети")

    monkeypatch.setattr(ww, "get_weather_text", boom)
    cfg = _sched_cfg(tmp_path)
    cfg.paths.sounds_dir.mkdir()
    (cfg.paths.sounds_dir / "08.mp3").write_text("", encoding="utf-8")
    queue = RecordingController()
    worker = _sched_worker(
        cfg,
        queue,
        scheduler=ScriptedScheduler(
            [[ScheduleEntry("08:00", "weather"), ScheduleEntry("08:01", "08.mp3")]]
        ),
    )
    worker._schedule_once()
    assert queue.spoken == []
    assert queue.samples == [cfg.paths.sounds_dir / "08.mp3"]


# --- страховка consume в такте -------------------------------------------

class ConsumeController:
    """Заглушка контроллера: помнит вызовы идемпотентного ``_apply_consume``."""

    def __init__(self, source: str, *, fail: bool = False) -> None:
        self.source = source
        self.mpd = None
        self.fail = fail
        self.calls = 0

    def _apply_consume(self) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("MPD недоступен")


def _consume_worker(controller) -> WaveSyncWorker:
    return WaveSyncWorker(
        _cfg(),
        FakeWave(),
        controller,
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
    )


def test_tick_reasserts_consume_in_playlist_mode(monkeypatch) -> None:
    """В режиме «Мой плейлист» каждый такт (вновь) включает consume."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    controller = ConsumeController("playlist")
    worker = _consume_worker(controller)

    worker._maintenance_once()

    assert controller.calls == 1
    assert worker.snapshot()["error"] is None


def test_tick_does_not_reassert_consume_in_radio_mode(monkeypatch) -> None:
    """На радио consume не трогаем (страховка только для плейлиста)."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    controller = ConsumeController("radio")
    worker = _consume_worker(controller)

    worker._maintenance_once()

    assert controller.calls == 0
    assert worker.snapshot()["error"] is None


def test_reassert_consume_failure_does_not_break_tick(monkeypatch) -> None:
    """Сбой включения consume не выставляет ошибку такта и не рвёт воркер."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    controller = ConsumeController("playlist", fail=True)
    worker = _consume_worker(controller)

    worker._maintenance_once()

    assert controller.calls == 1
    assert worker.snapshot()["error"] is None


# --- независимость циклов -------------------------------------------------

def test_schedule_ticks_while_network_hangs(monkeypatch, tmp_path) -> None:
    """Расписание тикает, пока сетевой такт «висит» на SFTP."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    monkeypatch.setattr(ww, "get_weather_text", lambda cfg: "Погода")
    queue = RecordingController()
    started = threading.Event()
    blocked = threading.Event()
    spoken = threading.Event()

    def speak(text):
        queue.spoken.append(text)
        spoken.set()

    monkeypatch.setattr(queue, "speak", speak)

    def hanging_tick(cfg, wave, fetcher, q, target):
        started.set()
        blocked.wait(timeout=5)
        return {"added": []}

    cfg = _sched_cfg(tmp_path)
    cfg.autoplay.schedule_interval = 1.0
    worker = WaveSyncWorker(
        cfg,
        FakeWave(),
        queue,
        fetcher_factory=RecordingFetcher,
        tick_fn=hanging_tick,
        scheduler=ScriptedScheduler([[ScheduleEntry("08:00", "weather")]]),
    )
    worker.kick()  # запускает циклы и будит сетевой такт
    assert started.wait(2)
    assert spoken.wait(3)  # расписание не ждёт зависший SFTP
    assert not blocked.is_set()
    assert worker._thread is not None and worker._thread.is_alive()

    blocked.set()
    worker.stop()
    worker.join(timeout=5)
    assert queue.spoken == ["Погода"]


def test_consume_does_not_wait_for_network(monkeypatch) -> None:
    """Страховка consume тикает, пока сетевой SFTP-такт «висит»."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    started = threading.Event()
    blocked = threading.Event()
    consumed = threading.Event()

    class WatchConsumeController(ConsumeController):
        def _apply_consume(self):
            super()._apply_consume()
            consumed.set()

    def hanging_tick(cfg, wave, fetcher, q, target):
        started.set()
        blocked.wait(timeout=5)
        return {"added": []}

    controller = WatchConsumeController("playlist")
    worker = WaveSyncWorker(
        _cfg(consume_interval=1.0),
        FakeWave(),
        controller,
        fetcher_factory=RecordingFetcher,
        tick_fn=hanging_tick,
    )
    worker.kick()
    assert started.wait(2)
    assert consumed.wait(3)  # consume не ждёт SFTP
    assert not blocked.is_set()

    blocked.set()
    worker.stop()
    worker.join(timeout=5)
    assert controller.calls >= 1


def test_stop_terminates_all_threads(monkeypatch) -> None:
    """Остановка воркера завершает все циклы, зарегистрированные в Workers."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    workers = Workers()
    worker = WaveSyncWorker(
        _cfg(),
        FakeWave(),
        object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
        workers=workers,
    )
    worker.start()
    assert set(workers.alive()) == {
        "wave-sync",
        "wave-schedule",
        "wave-amp",
        "wave-maintenance",
    }

    worker.stop()
    worker.join(timeout=5)

    assert workers.alive() == []
    assert [t.name for t in worker._threads if t.is_alive()] == []


def test_error_in_one_work_does_not_stop_its_loop(monkeypatch, tmp_path) -> None:
    """Сбой работы логируется, но следующие такты того же цикла выполняются."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    cfg = _sched_cfg(tmp_path)
    cfg.autoplay.schedule_interval = 1.0
    worker = _sched_worker(cfg, RecordingController())
    calls = []
    recovered = threading.Event()

    def flaky_schedule():
        calls.append("tick")
        if len(calls) == 1:
            raise RuntimeError("boom")
        recovered.set()

    monkeypatch.setattr(worker, "_dispatch_schedule", flaky_schedule)
    worker.start()
    assert recovered.wait(4)  # второй такт состоялся после сбоя первого
    assert len(calls) >= 2
    assert any(t.name == "wave-schedule" and t.is_alive() for t in worker._threads)

    worker.stop()
    worker.join(timeout=5)


def test_kick_after_stop_does_not_leave_running(monkeypatch) -> None:
    """``kick()`` после ``stop()`` не оставляет ``running=True`` навсегда."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    worker = WaveSyncWorker(
        _cfg(),
        FakeWave(),
        object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
    )
    worker.stop()

    snapshot = worker.kick()

    assert snapshot["running"] is False
    assert worker.wait_idle(timeout=0.5)["running"] is False


def test_start_failure_keeps_worker_restartable(monkeypatch, caplog) -> None:
    """Сбой spawn не оставляет ``_started=True`` и не роняет вызывающего."""
    monkeypatch.setattr(ww, "_renice", lambda *_a, **_k: None)
    workers = Workers()
    original_spawn = workers.spawn
    attempts = {"n": 0}

    def flaky_spawn(name, target, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 2:
            raise RuntimeError("spawn сломан")
        return original_spawn(name, target, **kwargs)

    monkeypatch.setattr(workers, "spawn", flaky_spawn)
    worker = WaveSyncWorker(
        _cfg(),
        FakeWave(),
        object(),
        fetcher_factory=RecordingFetcher,
        tick_fn=lambda *a, **k: {"added": []},
        workers=workers,
    )

    with caplog.at_level("ERROR"):
        worker.start()  # не должен бросить наружу

    assert "Синхронизация волны не запущена" in caplog.text
    assert worker.snapshot()["running"] is False
    assert worker._started is False

    worker.stop()
    worker.join(timeout=5)


# --- сетевой такт: в простое не ходим на сервер ----------------------------


class _Queue:
    """Заглушка очереди: только ``queue_files`` (как у RadioController)."""

    def __init__(self, count: int) -> None:
        self._names = [f"t{i}.ogg" for i in range(count)]

    def queue_files(self):
        return list(self._names)


class _Autoplay:
    """Заглушка автоплея: считает такты."""

    def __init__(self) -> None:
        self.ticks = 0

    def tick(self, fetcher=None) -> None:
        self.ticks += 1


def _cfg_paths(tmp_path, **kwargs) -> SimpleNamespace:
    """Конфиг с ``paths.data_dir`` (его читает проверка отложенных заказов)."""
    cfg = _cfg(**kwargs)
    cfg.paths = SimpleNamespace(data_dir=tmp_path)
    return cfg


def _spy_worker(queue, wave=None, *, cfg=None, autoplay=None):
    """Воркер с фейковым фетчером и счётчиками такта."""
    calls = {"factory": 0, "tick": 0}

    def factory():
        calls["factory"] += 1
        return RecordingFetcher()

    def tick_fn(cfg, wave, fetcher, queue, list_target):
        calls["tick"] += 1
        return {"added": []}

    worker = WaveSyncWorker(
        cfg or _cfg(list_target=3),
        wave or FakeWave(),
        queue,
        fetcher_factory=factory,
        tick_fn=tick_fn,
        autoplay=autoplay,
    )
    return worker, calls


def test_idle_tick_does_not_touch_server(monkeypatch, tmp_path) -> None:
    """Очередь полна, волна не грузится — ни одного SSH-подключения.

    Раньше каждый такт (10 с на устройстве) открывал SFTP-сессию круглосуточно:
    300+ входов в час впустую. Autoplay при этом продолжает работать локально
    (resume/fallback).
    """
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    autoplay = _Autoplay()
    worker, calls = _spy_worker(
        _Queue(3), cfg=_cfg_paths(tmp_path), autoplay=autoplay
    )
    worker._first_network_tick = False  # это не первый такт после старта

    worker._network_once()

    assert calls == {"factory": 0, "tick": 0}
    assert autoplay.ticks == 1


def test_tick_runs_when_queue_below_target(monkeypatch, tmp_path) -> None:
    """Очередь опустела — такт идёт в сеть за добором."""
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    worker, calls = _spy_worker(_Queue(1), cfg=_cfg_paths(tmp_path))
    worker._first_network_tick = False

    worker._network_once()

    assert calls == {"factory": 1, "tick": 1}


def test_tick_runs_while_wave_pending(monkeypatch, tmp_path) -> None:
    """Волна заказана и грузится — опрашиваем сервер, даже если очередь полна."""
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    worker, calls = _spy_worker(
        _Queue(3), wave=FakeWave(True), cfg=_cfg_paths(tmp_path)
    )
    worker._first_network_tick = False

    worker._network_once()

    assert calls == {"factory": 1, "tick": 1}


def test_tick_runs_with_deferred_order(monkeypatch, tmp_path) -> None:
    """Есть отложенный заказ — его надо отправить, значит сеть нужна."""
    monkeypatch.setattr(
        ww, "load_pending_orders", lambda *a, **k: [{"query": "X", "ts": 0.0}]
    )
    worker, calls = _spy_worker(_Queue(3), cfg=_cfg_paths(tmp_path))
    worker._first_network_tick = False

    worker._network_once()

    assert calls == {"factory": 1, "tick": 1}


def test_first_tick_always_hits_server(monkeypatch, tmp_path) -> None:
    """Первый такт после старта — всегда с сетью (known.txt + остатки)."""
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    worker, calls = _spy_worker(_Queue(3), cfg=_cfg_paths(tmp_path))

    worker._network_once()  # первый: сеть нужна
    assert calls["tick"] == 1

    worker._network_once()  # второй: очередь полна, запросов нет — пропуск
    assert calls["tick"] == 1


def test_network_interval_slow_when_idle() -> None:
    """Опрос: частый только пока волна в пути, иначе спокойный ритм."""
    idle = WaveSyncWorker(
        _cfg(poll_interval=10.0), FakeWave(False), _Queue(0)
    )
    assert idle.network_interval == ww.IDLE_POLL_INTERVAL
    busy = WaveSyncWorker(_cfg(poll_interval=10.0), FakeWave(True), _Queue(0))
    assert busy.network_interval == 10.0


def test_network_interval_backs_off_while_pending() -> None:
    """В ожидании волны период растёт по времени: 10, 15, 20, 30, 45, 60."""
    busy = WaveSyncWorker(_cfg(poll_interval=10.0), FakeWave(True), _Queue(0))
    waits = []
    for age in (0.0, 16.0, 31.0, 51.0, 81.0, 121.0):
        busy._pending_since = time.monotonic() - age
        waits.append(busy.network_interval)
    assert waits == [10.0, 15.0, 20.0, 30.0, 45.0, 60.0]


def test_network_interval_resets_after_wave() -> None:
    """Волна пришла (или ожидания нет) — спокойный период."""
    wave = FakeWave(True)
    busy = WaveSyncWorker(_cfg(poll_interval=10.0), wave, _Queue(0))
    busy._pending_since = time.monotonic() - 90.0
    assert busy.network_interval == 45.0
    wave._pending = False
    assert busy.network_interval == ww.IDLE_POLL_INTERVAL


class _WaveStub:
    """Волна с подписью/пунктами — для проверки лога прихода манифеста."""

    def __init__(self, sig="s1", titles=(), available=(), pending=False) -> None:
        self.sig = sig
        self.titles = list(titles)
        self.available_names = list(available)
        self._pending = pending

    def is_pending(self) -> bool:
        return self._pending

    def read(self):
        return (self.sig, list(self.titles), 0, None)

    def available(self):
        return list(self.available_names)


def test_network_once_logs_wave_arrival(tmp_path, caplog, monkeypatch) -> None:
    """Новая волна логируется: размер, сколько с диска и с сервера."""
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    music = tmp_path / "music"
    music.mkdir()
    (music / "На диске.ogg").write_bytes(b"x")
    cfg = _cfg_paths(tmp_path)
    cfg.paths.music_dir = music
    cfg.autoplay.poll_interval = 10.0
    wave = _WaveStub(
        sig="new",
        titles=["На диске", "Серверный трек"],
        available=["Серверный трек.ogg"],
    )
    worker, _calls = _spy_worker(_Queue(0), wave=wave, cfg=cfg)
    with caplog.at_level(logging.INFO, logger="radio.wave_worker"):
        worker._log_wave_arrival("old")
    assert "волна: пунктов 2, с диска 1, с сервера 1" in caplog.text


def test_network_once_warns_empty_wave(tmp_path, caplog) -> None:
    """Пустой манифест (сервер ничего не нашёл) виден в логе как warning."""
    cfg = _cfg_paths(tmp_path)
    cfg.paths.music_dir = tmp_path
    wave = _WaveStub(sig="err", titles=[])
    worker, _calls = _spy_worker(_Queue(0), wave=wave, cfg=cfg)
    with caplog.at_level(logging.WARNING, logger="radio.wave_worker"):
        worker._log_wave_arrival("old")
    assert "волна пустая" in caplog.text


def test_network_once_tracks_wave_wait(tmp_path, monkeypatch) -> None:
    """Такт запоминает начало ожидания и сбрасывает его при новой волне."""
    monkeypatch.setattr(ww, "load_pending_orders", lambda *a, **k: [])
    cfg = _cfg_paths(tmp_path)
    cfg.paths.music_dir = tmp_path
    wave = _WaveStub(sig="same", pending=True)
    worker, _calls = _spy_worker(_Queue(3), wave=wave, cfg=cfg)

    worker._network_once()
    assert worker._pending_since is not None

    wave.sig = "new"
    wave._pending = False
    worker._network_once()
    assert worker._pending_since is None
