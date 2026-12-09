"""Тесты праздников и дней рождения: разбор legacy-файлов и расчёт дат."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from radio import holidays

_DATA = Path(__file__).resolve().parents[1] / "data" / "schedule"
HOLIDAY_FILE = _DATA / "holidays.txt"
BIRTHDAY_FILE = _DATA / "birthdays.txt"


def _write(path, text: str, encoding: str = "utf-8") -> None:
    """Пишет текст в файл (по умолчанию UTF-8)."""
    path.write_text(text, encoding=encoding)


def _meeus_orthodox_easter(year: int) -> date:
    """Независимый расчёт Пасхи: юлианский алгоритм Меёса + 13 дней."""
    a = year % 4
    b = year % 7
    c = year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month = (d + e + 114) // 31
    day = ((d + e + 114) % 31) + 1
    return date(year, month, day) + timedelta(days=13)


def test_calculate_easter_known_years() -> None:
    """Православная Пасха в григорианском календаре - известные годы."""
    assert holidays.calculate_easter(2023) == date(2023, 4, 16)
    assert holidays.calculate_easter(2024) == date(2024, 5, 5)
    assert holidays.calculate_easter(2025) == date(2025, 4, 20)
    assert holidays.calculate_easter(2026) == date(2026, 4, 12)


def test_calculate_easter_matches_meeus_1900_2099() -> None:
    """Пасха совпадает с независимым алгоритмом на всём сроке 1900-2099."""
    for year in range(1900, holidays.EASTER_LAST_YEAR + 1):
        assert holidays.calculate_easter(year) == _meeus_orthodox_easter(year)


def test_orthodox_floating_offsets_all_years_2020_2099() -> None:
    """Смещения православных праздников и дни недели верны до 2099 года."""
    for year in range(2020, holidays.EASTER_LAST_YEAR + 1):
        days = holidays.orthodox_floating(year)
        easter = days["Пасха"]
        assert days["Масленица"] == easter - timedelta(days=55)
        assert days["Масленица"].weekday() == 0
        assert days["Красная горка"] == easter + timedelta(days=7)
        assert days["Красная горка"].weekday() == 6
        assert days["Радоница"] == easter + timedelta(days=9)
        assert days["Радоница"].weekday() == 1
        assert days["День Святой Троицы"] == easter + timedelta(days=49)
        assert days["День Святой Троицы"].weekday() == 6


def test_orthodox_floating_offsets() -> None:
    """Праздники, зависящие от Пасхи, считаются от её даты."""
    days = holidays.orthodox_floating(2024)
    easter = date(2024, 5, 5)
    assert days["Пасха"] == easter
    assert days["Красная горка"] == date(2024, 5, 12)
    assert days["Радоница"] == date(2024, 5, 14)
    assert days["Вербное воскресенье"] == date(2024, 4, 28)
    assert days["День Святой Троицы"] == date(2024, 6, 23)
    assert days["Масленица"] == date(2024, 3, 11)


def test_calculate_floating_date_first_and_last() -> None:
    """Расчёт плавающих праздников: первая неделя и последняя неделя."""
    # Первый понедельник мая 2024 - 6 мая.
    assert holidays.calculate_floating_date(2024, 5, 1, 0) == date(2024, 5, 6)
    # Последнее воскресенье мая 2024 - 26 мая.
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


def test_parse_holiday_file_tab_separator(tmp_path) -> None:
    """Разделителем даты и названия может быть таб."""
    path = tmp_path / "holiday.txt"
    _write(path, "09:05\tДень Победы\n")
    fixed, floating = holidays.parse_holiday_file(path)
    assert fixed[(5, 9)] == ["День Победы"]
    assert floating == []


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


def test_utf8_bom_files_parse(tmp_path) -> None:
    """Файлы с UTF-8 BOM разбираются без потери первой строки."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n", encoding="utf-8-sig")
    _write(birthday_file, "Иван\t01.01.1990\n", encoding="utf-8-sig")

    fixed, _ = holidays.parse_holiday_file(holiday_file)
    assert fixed[(5, 9)] == ["День Победы"]
    parsed = holidays.parse_birthday_file(birthday_file)
    assert [(item.name, item.date) for item in parsed] == [
        ("Иван", date(1990, 1, 1))
    ]


def test_birthdays_for_date_age(tmp_path) -> None:
    """Возраст именинника вычисляется на дату."""
    path = tmp_path / "birthday.txt"
    _write(path, "Иван Иванов\t15.03.1990\n")
    lines = holidays.birthdays_for_date(date(2026, 3, 15), path)
    assert lines == ["36 лет отмечает Иван Иванов"]


def test_birthdays_for_date_age_suffixes(tmp_path) -> None:
    """Склонение возраста: 1 год, 2 года, 5/11 лет, 21 год."""
    path = tmp_path / "birthday.txt"
    _write(
        path,
        "Один\t01.01.2025\n"
        "Два\t01.01.2024\n"
        "Пять\t01.01.2021\n"
        "Одиннадцать\t01.01.2015\n"
        "Двадцать один\t01.01.2005\n",
    )
    lines = holidays.birthdays_for_date(date(2026, 1, 1), path)
    assert lines == [
        "1 год отмечает Один",
        "2 года отмечает Два",
        "5 лет отмечает Пять",
        "11 лет отмечает Одиннадцать",
        "21 год отмечает Двадцать один",
    ]


def test_birthdays_for_date_future_birth_year_skipped(tmp_path) -> None:
    """День рождения с будущим годом рождения не показывается."""
    path = tmp_path / "birthday.txt"
    _write(path, "Будущий\t01.01.2030\n")
    assert holidays.birthdays_for_date(date(2026, 1, 1), path) == []


def test_feb29_matches_feb28_in_non_leap_year(tmp_path) -> None:
    """29 февраля поздравляем 28 февраля в невисокосный год."""
    path = tmp_path / "birthday.txt"
    _write(path, "Февральский\t29.02.2000\n")
    assert holidays.birthdays_for_date(date(2026, 2, 28), path) == [
        "26 лет отмечает Февральский"
    ]


def test_feb29_does_not_match_feb28_in_leap_year(tmp_path) -> None:
    """В високосный год 28 февраля - не день рождения рождённого 29-го."""
    path = tmp_path / "birthday.txt"
    _write(path, "Февральский\t29.02.2000\n")
    assert holidays.birthdays_for_date(date(2024, 2, 28), path) == []
    assert holidays.birthdays_for_date(date(2024, 2, 29), path) == [
        "24 года отмечает Февральский"
    ]


def test_get_holiday_text_one_holiday_exact(tmp_path) -> None:
    """Один праздник - точная фраза в единственном числе."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 9)
    )
    assert text == "Сегодня праздник: День Победы."


def test_get_holiday_text_plural_holidays_joined(tmp_path) -> None:
    """Несколько праздников - множественное число и «и»."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n09:05 Тестовый праздник\n")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 9)
    )
    assert text == "Сегодня праздники: День Победы и Тестовый праздник."


def test_get_holiday_text_duplicate_holidays_deduped(tmp_path) -> None:
    """Одинаковые названия праздников не дублируются."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n09:05 День Победы\n")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 9)
    )
    assert text == "Сегодня праздник: День Победы."


def test_get_holiday_text_one_birthday(tmp_path) -> None:
    """Один именинник - «день рождения отмечает»."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "")
    _write(birthday_file, "Иван\t01.01.1990\n")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 9)
    )
    assert text == "Сегодня день рождения отмечает Иван - 36 лет."


def test_get_holiday_text_multiple_birthdays(tmp_path) -> None:
    """Несколько именинников - «дни рождения отмечают»."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "")
    _write(birthday_file, "Иван\t01.01.1990\nПётр\t01.01.2001\n")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 9)
    )
    assert text == (
        "Сегодня дни рождения отмечают Иван - 36 лет и Пётр - 25 лет."
    )


def test_get_holiday_text_holiday_and_birthday(tmp_path) -> None:
    """Праздник и день рождения - «Также»."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "01:01 Новый год\n")
    _write(birthday_file, "Иван\t01.01.1990\n")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 9)
    )
    assert text == (
        "Сегодня праздник: Новый год. "
        "Также день рождения отмечает Иван - 36 лет."
    )


def test_get_holiday_text_empty_today_exact(tmp_path) -> None:
    """Пустые файлы до полудня - точная фраза про сегодня."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 9)
    )
    assert text == "Сегодня праздников и дней рождения нет."


def test_get_holiday_text_empty_tomorrow_exact(tmp_path) -> None:
    """Пустые файлы после полудня - точная фраза про завтра."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 15)
    )
    assert text == "Завтра праздников и дней рождения нет."


def test_get_holiday_text_both_files_missing(tmp_path) -> None:
    """Если нет обоих файлов - пустая строка."""
    text = holidays.get_holiday_text(
        tmp_path / "holiday.txt",
        tmp_path / "birthday.txt",
        now=datetime(2026, 1, 1, 9),
    )
    assert text == ""


def test_get_holiday_text_one_file_missing(tmp_path) -> None:
    """Отсутствие одного файла не мешает второму."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "09:05 День Победы\n")
    assert holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 5, 9, 9)
    ) == "Сегодня праздник: День Победы."

    missing_holiday = tmp_path / "нет-праздников.txt"
    _write(birthday_file, "Иван\t01.01.1990\n")
    assert holidays.get_holiday_text(
        missing_holiday, birthday_file, now=datetime(2026, 1, 1, 9)
    ) == "Сегодня день рождения отмечает Иван - 36 лет."


def test_get_holiday_text_tomorrow_keeps_today_birthday(tmp_path) -> None:
    """После полудня не теряем сегодняшний день рождения, говоря о завтра."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "02:01 Завтрашний праздник\n")
    _write(birthday_file, "Иван\t01.01.1990\n")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 15)
    )
    assert text == (
        "Сегодня день рождения отмечает Иван - 36 лет. "
        "Завтра праздник: Завтрашний праздник."
    )


def test_get_holiday_text_tomorrow_empty_falls_back_to_today(tmp_path) -> None:
    """После полудня при пустом завтра говорим о сегодняшнем празднике."""
    holiday_file = tmp_path / "holiday.txt"
    birthday_file = tmp_path / "birthday.txt"
    _write(holiday_file, "01:01 Новый год\n")
    _write(birthday_file, "")
    text = holidays.get_holiday_text(
        holiday_file, birthday_file, now=datetime(2026, 1, 1, 15)
    )
    assert text == "Сегодня праздник: Новый год."


def test_bundled_calendar_has_state_church_and_professional_days() -> None:
    """В поставляемом календаре есть праздники всех трёх слоёв."""
    assert "День Победы" in holidays.holidays_for_date(
        date(2026, 5, 9), HOLIDAY_FILE
    )
    assert "Рождество Христово" in holidays.holidays_for_date(
        date(2026, 1, 7), HOLIDAY_FILE
    )
    assert "День защитника Отечества" in holidays.holidays_for_date(
        date(2026, 2, 23), HOLIDAY_FILE
    )
    assert "День защитника Отечества" not in holidays.holidays_for_date(
        date(2026, 2, 9), HOLIDAY_FILE
    )
    assert "День народного единства" in holidays.holidays_for_date(
        date(2026, 11, 4), HOLIDAY_FILE
    )
    assert "Казанская икона Божией Матери" in holidays.holidays_for_date(
        date(2026, 11, 4), HOLIDAY_FILE
    )
    assert "Иверская икона Божией Матери" in holidays.holidays_for_date(
        date(2026, 10, 26), HOLIDAY_FILE
    )
    assert "День таможенника" in holidays.holidays_for_date(
        date(2026, 10, 25), HOLIDAY_FILE
    )
    assert "День автомобилиста" in holidays.holidays_for_date(
        date(2026, 10, 25), HOLIDAY_FILE
    )
    assert "День матери" in holidays.holidays_for_date(
        date(2026, 11, 29), HOLIDAY_FILE
    )


def test_bundled_calendar_october_week_text() -> None:
    """На неделе 20-26 октября 2026 уже есть что объявить."""
    expected = {
        date(2026, 10, 20): "День военного связиста",
        date(2026, 10, 22): "День белых журавлей",
        date(2026, 10, 23): "День работников рекламы",
        date(2026, 10, 24): "День подразделений специального назначения",
        date(2026, 10, 26): "Иверская икона Божией Матери",
    }
    for day, name in expected.items():
        text = holidays.get_holiday_text(
            HOLIDAY_FILE,
            BIRTHDAY_FILE,
            now=datetime(day.year, day.month, day.day, 9),
        )
        assert name in text

    text_25 = holidays.get_holiday_text(
        HOLIDAY_FILE, BIRTHDAY_FILE, now=datetime(2026, 10, 25, 9)
    )
    assert text_25 == "Сегодня праздники: День таможенника и День автомобилиста."


def test_bundled_fixed_calendar_is_valid_until_2099() -> None:
    """Все фиксированные даты календаря существуют в каждом году до 2099."""
    fixed, _ = holidays.parse_holiday_file(HOLIDAY_FILE)
    assert fixed
    for year in range(2020, holidays.EASTER_LAST_YEAR + 1):
        for month, day in fixed:
            assert date(year, month, day)


def test_bundled_floating_calendar_is_valid_until_2099() -> None:
    """Все плавающие формулы дают нужный месяц и день недели до 2099."""
    _, floating = holidays.parse_holiday_file(HOLIDAY_FILE)
    assert floating
    for holiday in floating:
        for year in range(2020, holidays.EASTER_LAST_YEAR + 1):
            when = holidays.calculate_floating_date(
                year, holiday.month, holiday.week, holiday.weekday
            )
            assert when.year == year
            assert when.month == holiday.month
            assert when.weekday() == holiday.weekday


def test_bundled_calendar_announces_in_2099() -> None:
    """Календарь работает не только в 2026, но и в 2099 году."""
    motorist = holidays.calculate_floating_date(2099, 10, 0, 6)
    text = holidays.get_holiday_text(
        HOLIDAY_FILE,
        BIRTHDAY_FILE,
        now=datetime(motorist.year, motorist.month, motorist.day, 9),
    )
    assert "День автомобилиста" in text

    easter = holidays.calculate_easter(2099)
    text = holidays.get_holiday_text(
        HOLIDAY_FILE,
        BIRTHDAY_FILE,
        now=datetime(easter.year, easter.month, easter.day, 9),
    )
    assert "Пасха" in text
