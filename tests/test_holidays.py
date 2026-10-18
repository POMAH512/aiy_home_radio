"""Тесты праздников и дней рождения: разбор legacy-файлов и расчёт дат."""

from __future__ import annotations

from datetime import date, datetime

from radio import holidays


def _write(path, text: str) -> None:
    """Пишет текст в файл в UTF-8."""
    path.write_text(text, encoding="utf-8")


def test_calculate_easter_known_years() -> None:
    """Православная Пасха в григорианском календаре — известные годы."""
    assert holidays.calculate_easter(2023) == date(2023, 4, 16)
    assert holidays.calculate_easter(2024) == date(2024, 5, 5)
    assert holidays.calculate_easter(2025) == date(2025, 4, 20)
    assert holidays.calculate_easter(2026) == date(2026, 4, 12)


def test_orthodox_floating_offsets() -> None:
    """Праздники, зависящие от Пасхи, считаются от её даты."""
    days = holidays.orthodox_floating(2024)
    easter = date(2024, 5, 5)
    assert days["Пасха"] == easter
    assert days["Вербное воскресенье"] == date(2024, 4, 28)
    assert days["День Святой Троицы"] == date(2024, 6, 23)


def test_calculate_floating_date_first_and_last() -> None:
    """Расчёт плавающих праздников: первая неделя и последняя неделя."""
    # Первый понедельник мая 2024 — 6 мая.
    assert holidays.calculate_floating_date(2024, 5, 1, 0) == date(2024, 5, 6)
    # Последнее воскресенье мая 2024 — 26 мая.
    assert holidays.calculate_floating_date(2024, 5, 0, 6) == date(2024, 5, 26)


def test_parse_holiday_file(tmp_path) -> None:
    """Разбор фиксированных и плавающих праздников, пропуск комментариев."""
    path = tmp_path / "holiday.txt"
    _write(
        path,
        "# комментарий\n"
        "07:01 Рождество\n"
        "\n"
        "09:05 День Победы\n"
        "2:2:0 День защитника Отечества\n",
    )
    fixed, floating = holidays.parse_holiday_file(path)
    assert fixed[(1, 7)] == ["Рождество"]
    assert fixed[(5, 9)] == ["День Победы"]
    assert len(floating) == 1
    entry = floating[0]
    assert (entry.month, entry.week, entry.weekday) == (2, 2, 0)
    assert entry.name == "День защитника Отечества"


def test_parse_holiday_file_missing(tmp_path) -> None:
    """Отсутствующий файл не приводит к ошибке."""
    fixed, floating = holidays.parse_holiday_file(tmp_path / "нет.txt")
    assert fixed == {} and floating == []


def test_holidays_for_date_fixed(tmp_path) -> None:
    """Фиксированный праздник находится по дате."""
    path = tmp_path / "holiday.txt"
    _write(path, "09:05 День Победы\n")
    names = holidays.holidays_for_date(date(2026, 5, 9), path)
    assert "День Победы" in names


def test_floating_holiday_found_by_date(tmp_path) -> None:
    """Плавающий праздник находится по вычисленной дате."""
    # Второй понедельник февраля 2026: Feb 9.
    expected = holidays.calculate_floating_date(2026, 2, 2, 0)
    path = tmp_path / "holiday.txt"
    _write(path, "2:2:0 Тестовый праздник\n")
    names = holidays.holidays_for_date(expected, path)
    assert "Тестовый праздник" in names


def test_parse_birthday_file(tmp_path) -> None:
    """Разбор дней рождения с табом и пробелами."""
    path = tmp_path / "birthday.txt"
    _write(path, "Иван Иванов\t15.03.1990\nПётр Петров 01.01.2000\nмусор\n")
    birthdays = holidays.parse_birthday_file(path)
    assert len(birthdays) == 2
    assert birthdays[0].name == "Иван Иванов"
    assert birthdays[0].date == date(1990, 3, 15)


def test_birthdays_for_date_age(tmp_path) -> None:
    """Возраст именинника вычисляется на дату."""
    path = tmp_path / "birthday.txt"
    _write(path, "Иван Иванов\t15.03.1990\n")
    lines = holidays.birthdays_for_date(date(2026, 3, 15), path)
    assert lines == ["36 лет отмечает Иван Иванов"]


def test_get_holiday_text_today(tmp_path) -> None:
    """До полудня говорим про сегодняшний праздник."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n")
    _write(birthday_file, "Тест\t09.05.2000\n")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 9)
    )
    assert text.startswith("Сегодня")
    assert "День Победы" in text
    assert "отмечает Тест" in text


def test_get_holiday_text_tomorrow_empty(tmp_path) -> None:
    """После полудня говорим про завтра; при отсутствии событий — про их нет."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 15)
    )
    assert text.startswith("Завтра")
    assert "нет" in text
