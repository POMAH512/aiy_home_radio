"""Тесты пофразового воспроизведения с предзагрузкой синтеза."""

from __future__ import annotations

import logging
import threading

import pytest

from radio.audio.sequence import run_sequence


def test_sequence_plays_all_phrases_in_order() -> None:
    """Фразы играются в исходном порядке."""
    played: list = []
    sleeps: list = []

    run_sequence(
        ["a", "b", "c"],
        lambda text: f"path:{text}",
        played.append,
        sleep=sleeps.append,
    )

    assert played == ["path:a", "path:b", "path:c"]


def test_sequence_gap_between_but_not_after_last() -> None:
    """Пауза 200 мс между фразами и НЕ после последней."""
    sleeps: list = []

    run_sequence(
        ["a", "b", "c"],
        lambda text: text,
        lambda path: None,
        gap_ms=200.0,
        sleep=sleeps.append,
    )

    assert sleeps == [pytest.approx(0.2), pytest.approx(0.2)]


def test_sequence_custom_gap_and_single_phrase() -> None:
    """Одна фраза: пауз нет; ``gap_ms`` переводится в секунды."""
    sleeps: list = []
    run_sequence(["only"], lambda text: text, lambda path: None, sleep=sleeps.append)
    assert sleeps == []

    sleeps.clear()
    run_sequence(
        ["a", "b"],
        lambda text: text,
        lambda path: None,
        gap_ms=50,
        sleep=sleeps.append,
    )
    assert sleeps == [pytest.approx(0.05)]


def test_sequence_prefetches_next_before_play_ends() -> None:
    """Синтез N+1 уже начат, пока ещё играет N."""
    next_synthesis_started = threading.Event()
    order: list = []

    def synthesize(text: str) -> str:
        if text == "b":
            next_synthesis_started.set()
        return text

    def play(path: str) -> None:
        order.append(f"play:{path}")
        if path == "a":
            # Без prefetch'а этот wait истёк бы: синтез b пошёл бы только
            # после возврата из play(a).
            assert next_synthesis_started.wait(timeout=2.0)
            order.append("b-synth-started")

    run_sequence(["a", "b"], synthesize, play, gap_ms=0, sleep=lambda _s: None)

    assert order == ["play:a", "b-synth-started", "play:b"]


def test_sequence_prefetches_window_of_three() -> None:
    """К началу речи уже готовятся три следующие фразы (глубина окна)."""
    started = {"b": threading.Event(), "c": threading.Event(), "d": threading.Event()}

    def synthesize(text: str) -> str:
        if text in started:
            started[text].set()
        return text

    def play(path: str) -> None:
        if path == "a":
            assert started["b"].wait(timeout=2.0)
            assert started["c"].wait(timeout=2.0)

    run_sequence(["a", "b", "c", "d"], synthesize, play, gap_ms=0, sleep=lambda _s: None)


def test_sequence_synthesis_runs_off_main_thread() -> None:
    """Синтез идёт в отдельной нити и не блокирует проигрывание."""
    worker_names: list = []
    main_thread = threading.current_thread().name

    def synthesize(text: str) -> str:
        worker_names.append(threading.current_thread().name)
        return text

    run_sequence(
        ["a", "b"],
        synthesize,
        lambda path: None,
        gap_ms=0,
        sleep=lambda _s: None,
    )

    assert worker_names and all(name != main_thread for name in worker_names)


def test_sequence_any_failed_phrase_aborts(caplog) -> None:
    """Сбой синтеза ЛЮБОЙ фразы прерывает объявление (пользователь: р2д2)."""
    played: list = []

    def synthesize(text: str) -> str:
        if text == "b":
            raise RuntimeError("gTTS упал")
        return text

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="gTTS упал"):
            run_sequence(
                ["a", "b", "c"],
                synthesize,
                played.append,
                gap_ms=0,
                sleep=lambda _s: None,
            )

    assert played == ["a"]  # «c» уже не читаем
    assert any("b" in record.getMessage() for record in caplog.records)


def test_sequence_first_phrase_failure_is_raised() -> None:
    """Сбой ПЕРВОЙ фразы выходит наружу: музыку трогать нельзя."""
    played: list = []

    def synthesize(text: str) -> str:
        raise RuntimeError("сеть недоступна")

    with pytest.raises(RuntimeError, match="сеть недоступна"):
        run_sequence(
            ["a", "b"], synthesize, played.append, gap_ms=0, sleep=lambda _s: None
        )

    assert played == []


def test_sequence_failure_keeps_cause_and_index(caplog) -> None:
    """Третья фраза падает — в логе номер 3/4, исключение исходное."""
    played: list = []

    def synthesize(text: str) -> str:
        if text == "c":
            raise ValueError("429 Too Many Requests")
        return text

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ValueError):
            run_sequence(
                ["a", "b", "c", "d"],
                synthesize,
                played.append,
                gap_ms=0,
                sleep=lambda _s: None,
            )

    assert played == ["a", "b"]
    message = next(r.getMessage() for r in caplog.records if "3/4" in r.getMessage())
    assert "c" in message


def test_sequence_play_failure_does_not_stop_announcement(caplog) -> None:
    """Сбой проигрывания фразы: warning и переход к следующей."""
    attempted: list = []

    def play(path: str) -> None:
        attempted.append(path)
        if path == "a":
            raise OSError("плеер упал")

    with caplog.at_level(logging.WARNING):
        run_sequence(
            ["a", "b"], lambda text: text, play, gap_ms=0, sleep=lambda _s: None
        )

    assert attempted == ["a", "b"]
    assert any(
        "Не удалось проиграть" in record.getMessage() for record in caplog.records
    )


def test_sequence_empty_phrases_do_nothing() -> None:
    """Пустой список фраз — ни синтеза, ни проигрывания."""
    called: list = []
    run_sequence([], called.append, called.append)
    assert called == []


def test_sequence_separator_between_phrases_not_after_last() -> None:
    """``separator`` вызывается после каждой фразы, кроме последней."""
    order: list = []

    run_sequence(
        ["a", "b", "c"],
        lambda text: text,
        lambda path: order.append(("play", path)),
        gap_ms=100,
        sleep=lambda _s: pytest.fail("sleep не нужен при separator"),
        separator=lambda: order.append(("separator",)),
    )

    assert order == [
        ("play", "a"),
        ("separator",),
        ("play", "b"),
        ("separator",),
        ("play", "c"),
    ]


def test_sequence_separator_single_phrase_never_called() -> None:
    """Одна фраза: разделитель не нужен."""
    separators: list = []
    run_sequence(
        ["only"],
        lambda text: text,
        lambda path: None,
        gap_ms=100,
        separator=lambda: separators.append(1),
    )
    assert separators == []


def test_sequence_without_separator_keeps_sleep() -> None:
    """Без ``separator`` поведение прежнее: sleep(gap) между фразами."""
    sleeps: list = []
    run_sequence(
        ["a", "b"],
        lambda text: text,
        lambda path: None,
        gap_ms=75,
        sleep=sleeps.append,
        separator=None,
    )
    assert sleeps == [pytest.approx(0.075)]
