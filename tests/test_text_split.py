"""Тесты нарезки текста на фразы для пофразового синтеза."""

from __future__ import annotations

import re

from radio.text_split import split_sentences


def _normalized(text: str) -> str:
    """Текст с нормализованными пробелами (как внутри split_sentences)."""
    return re.sub(r"\s+", " ", text).strip()


def test_split_regular_text_by_sentences() -> None:
    """Обычный текст режется по точкам; длинные фразы не склеиваются."""
    text = (
        "Сегодня за окном хорошая погода и светит солнце. "
        "Завтра обещают дождь и сильный ветер."
    )
    assert split_sentences(text) == [
        "Сегодня за окном хорошая погода и светит солнце.",
        "Завтра обещают дождь и сильный ветер.",
    ]


def test_split_keeps_all_terminators_and_punctuation() -> None:
    """``!``, ``?``, ``…`` остаются в конце своих фраз, ничего не теряется."""
    text = (
        "Это очень длинное предложение с восклицанием на конце! "
        "Неужели это правда и можно проверить? Возможно…"
    )
    parts = split_sentences(text)
    assert parts[0].endswith("!")
    assert parts[1].endswith("?")
    assert parts[-1].endswith("…")
    assert " ".join(parts) == _normalized(text)


def test_split_newlines_are_sentence_boundaries() -> None:
    """Переводы строк тоже граница фразы (даже без точки)."""
    text = (
        "Первая строка без точки и без запятой вообще\n"
        "Вторая строка без точки и без запятой вообще"
    )
    assert split_sentences(text) == [
        "Первая строка без точки и без запятой вообще",
        "Вторая строка без точки и без запятой вообще",
    ]


def test_split_long_sentence_by_commas_then_spaces() -> None:
    """Длинная фраза без точек: сперва по запятым, затем по пробелам."""
    text = (
        "Первая часть предложения без точки, "
        "вторая часть тоже без точки, "
        "третья часть завершает мысль"
    )
    parts = split_sentences(text, limit=40)
    assert all(len(part) <= 40 for part in parts)
    assert len(parts) > 1
    assert " ".join(parts) == _normalized(text)
    # Запятые остались слева от разрезов.
    assert parts[0].endswith(",")


def test_split_long_sentence_without_punctuation_by_spaces() -> None:
    """Без запятых длинная фраза режется по пробелам, слова целы."""
    text = " ".join(["слово"] * 20)
    parts = split_sentences(text, limit=30)
    assert all(len(part) <= 30 for part in parts)
    assert " ".join(parts) == text
    assert all("слово" in part for part in parts)


def test_split_word_longer_than_limit_is_hard_cut() -> None:
    """Слово длиннее лимита режется жёстко, но не теряется."""
    parts = split_sentences("супердлинноеслово", limit=5)
    assert all(len(part) <= 5 for part in parts)
    assert "".join(parts) == "супердлинноеслово"


def test_split_does_not_break_decimal_numbers() -> None:
    """Точка внутри числа не считается концом предложения."""
    text = (
        "Сегодня температура воздуха плюс 3.5 градуса по Цельсию. "
        "Ветер слабый."
    )
    assert split_sentences(text) == [
        "Сегодня температура воздуха плюс 3.5 градуса по Цельсию.",
        "Ветер слабый.",
    ]


def test_split_empty_and_whitespace() -> None:
    """Пустой ввод (включая пробелы/переводы строк) → пустой список."""
    assert split_sentences("") == []
    assert split_sentences("   \n\t  \n") == []
    assert split_sentences(None) == []  # type: ignore[arg-type]


def test_split_merges_short_fragments() -> None:
    """Короткий огрызок склеивается со следующей фразой."""
    text = "Ок. Сегодня очень хорошая погода за окном."
    assert split_sentences(text) == [
        "Ок. Сегодня очень хорошая погода за окном."
    ]


def test_split_does_not_merge_when_over_limit() -> None:
    """Огрызок не склеивается, если вместе получится длиннее ``limit``."""
    long_tail = "Слово " * 10  # 60 символов
    parts = split_sentences(f"Ок. {long_tail.strip()}", limit=30)
    assert parts[0] == "Ок."
    assert all(len(part) <= 30 for part in parts)
