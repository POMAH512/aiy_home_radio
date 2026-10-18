"""Тесты сетевых утилит: повторы, таймауты, отсутствие зависаний."""

from __future__ import annotations

import time

import pytest

from radio import netutil


def test_retry_success_first_try() -> None:
    """Успешный вызов не повторяется."""
    calls = []

    def fn():
        calls.append(1)
        return "ok"

    assert netutil.retry(fn, attempts=3) == "ok"
    assert len(calls) == 1


def test_retry_recovers_after_failures(monkeypatch) -> None:
    """Вызов повторяется и в итоге возвращает результат."""
    monkeypatch.setattr(netutil.time, "sleep", lambda _s: None)
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] < 3:
            raise OSError("временная ошибка")
        return "готово"

    assert netutil.retry(flaky, attempts=3, backoff=1.5) == "готово"
    assert state["n"] == 3


def test_retry_exhausts_and_raises(monkeypatch) -> None:
    """После всех попыток поднимается RetryError."""
    monkeypatch.setattr(netutil.time, "sleep", lambda _s: None)
    state = {"n": 0}

    def always_fail():
        state["n"] += 1
        raise OSError("нет сети")

    with pytest.raises(netutil.RetryError):
        netutil.retry(always_fail, attempts=2)
    assert state["n"] == 2


def test_retry_backoff_is_exponential(monkeypatch) -> None:
    """Задержки растут как backoff^(N-1)."""
    delays = []
    monkeypatch.setattr(netutil.time, "sleep", lambda s: delays.append(s))

    def always_fail():
        raise OSError("нет сети")

    with pytest.raises(netutil.RetryError):
        netutil.retry(always_fail, attempts=3, backoff=2.0)
    assert delays == [1.0, 2.0]


def test_call_with_timeout_returns_value() -> None:
    """Ограничение времени не мешает быстрому вызову."""
    assert netutil.call_with_timeout(lambda: 42, timeout=1.0) == 42


def test_call_with_timeout_none_runs_inline() -> None:
    """Без таймаута вызов идёт синхронно."""
    assert netutil.call_with_timeout(lambda: "x", None) == "x"


def test_call_with_timeout_raises_on_slow() -> None:
    """Медленный вызов прерывается TimeoutError (не зависаем)."""

    def slow():
        time.sleep(5)
        return "нет"

    with pytest.raises(TimeoutError):
        netutil.call_with_timeout(slow, timeout=0.05)


def test_retry_propagates_non_retryable(monkeypatch) -> None:
    """Исключения вне списка retry-able пробрасываются сразу."""
    monkeypatch.setattr(netutil.time, "sleep", lambda _s: None)

    def boom():
        raise ValueError("неверные данные")

    with pytest.raises(ValueError):
        netutil.retry(boom, attempts=3, exceptions=(OSError,))
