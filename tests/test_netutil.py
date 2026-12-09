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

# --- классификация ошибок и политика попыток ------------------------------

def test_is_network_error_dns_and_connection() -> None:
    """DNS и отказ соединения - «сеть недоступна»."""
    import socket

    assert netutil.is_network_error(socket.gaierror(-2, "Name or service not known"))
    assert netutil.is_network_error(ConnectionRefusedError(111, "refused"))
    assert netutil.is_network_error(ConnectionResetError(104, "reset"))


def test_is_network_error_ignores_timeout_and_http() -> None:
    """Таймаут и HTTP-ошибки - не сетевые: их повторяем больше раз."""
    assert not netutil.is_network_error(TimeoutError("превышен таймаут 8 с"))
    assert not netutil.is_network_error(ValueError("429"))


def test_is_network_error_walks_cause_chain() -> None:
    """Причина в __cause__ тоже учитывается (обёртки requests/urllib3)."""
    inner = ConnectionResetError(104, "reset by peer")
    outer = RuntimeError("request failed")
    outer.__cause__ = inner
    assert netutil.is_network_error(outer)


def test_retry_attempts_for_network_uses_fewer_tries(monkeypatch) -> None:
    """Сетевая ошибка: attempts_for снижает число попыток до 3."""
    monkeypatch.setattr(netutil.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise ConnectionRefusedError(111, "refused")

    def attempts_for(exc):
        return 3 if netutil.is_network_error(exc) else 5

    with pytest.raises(netutil.RetryError) as caught:
        netutil.retry(boom, attempts=5, attempts_for=attempts_for)

    assert calls["n"] == 3
    # В сообщении и в атрибуте - реальное число попыток, а не исходный лимит.
    assert caught.value.attempts == 3
    assert "за 3 попыток" in str(caught.value)


def test_retry_attempts_for_other_error_uses_all_tries(monkeypatch) -> None:
    """Обычная ошибка (таймаут): все 5 попыток."""
    monkeypatch.setattr(netutil.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise TimeoutError("медленно")

    def attempts_for(exc):
        return 3 if netutil.is_network_error(exc) else 5

    with pytest.raises(netutil.RetryError):
        netutil.retry(boom, attempts=5, attempts_for=attempts_for)

    assert calls["n"] == 5

def test_call_with_timeout_logs_abandoned_thread(caplog) -> None:
    """Оставленный поток пишется в журнал WARNING: утечку видно."""
    import logging

    def slow():
        time.sleep(2)
        return "поздно"

    with caplog.at_level(logging.WARNING, logger="radio.netutil"):
        with pytest.raises(TimeoutError):
            netutil.call_with_timeout(slow, timeout=0.02)
    assert any("оставлен" in record.getMessage() for record in caplog.records)
