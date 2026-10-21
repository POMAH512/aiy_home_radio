"""Тесты реестра фоновых потоков (``radio.workers``)."""

from __future__ import annotations

import threading
import time

from radio.workers import Workers


def test_spawn_runs_target_and_tracks_thread() -> None:
    workers = Workers()
    done = threading.Event()

    thread = workers.spawn("job", done.set)
    assert thread.name == "job"
    assert done.wait(timeout=2.0)
    thread.join(timeout=2.0)
    assert workers.alive() == []


def test_stop_all_calls_stoppers_in_reverse_order() -> None:
    """Что запущено позже — гасится раньше."""
    workers = Workers()
    calls: list[str] = []
    workers.register("first", lambda: calls.append("first"))
    workers.register("second", lambda: calls.append("second"))

    workers.stop_all(timeout=1.0)

    assert calls == ["second", "first"]


def test_stop_all_survives_failing_stopper() -> None:
    workers = Workers()
    calls: list[str] = []

    def boom() -> None:
        raise RuntimeError("стоп сломан")

    workers.register("boom", boom)
    workers.register("ok", lambda: calls.append("ok"))

    workers.stop_all(timeout=1.0)

    assert calls == ["ok"]


def test_stop_all_reports_stragglers() -> None:
    """Поток, который не хочет завершаться, возвращается по имени."""
    workers = Workers()
    stop = threading.Event()
    workers.spawn("stubborn", stop.wait)

    try:
        stragglers = workers.stop_all(timeout=0.2)
        assert stragglers == ["stubborn"]
    finally:
        stop.set()


def test_stop_all_is_idempotent() -> None:
    workers = Workers()
    calls: list[str] = []
    workers.register("one", lambda: calls.append("one"))

    workers.stop_all(timeout=0.5)
    workers.stop_all(timeout=0.5)

    assert calls == ["one"]


def test_stop_all_does_not_join_current_thread() -> None:
    """Если stop_all вызван из самого потока — не вешаемся на self-join."""
    workers = Workers()
    result: dict = {}

    def target() -> None:
        result["alive"] = workers.stop_all(timeout=0.5)

    thread = workers.spawn("self", target)
    thread.join(timeout=2.0)

    assert result["alive"] == []
    assert not thread.is_alive()
