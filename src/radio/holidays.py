"""Праздники и дни рождения.

``holidays.txt`` (по умолчанию ``data/schedule/holidays.txt``)
    - фиксированные даты: ``DD:MM Название`` (например ``07:01 Рождество``);
    - плавающие: ``M:W:D Название``, где ``M`` — месяц (1-12), ``W`` — неделя
      (1-5, либо ``0`` = последняя), ``D`` — день недели (0=Пн … 6=Вс);
    - строки, начинающиеся с ``#``, игнорируются;
    - секции файла: государственные, церковные, профессиональные и народные
      праздники. Это просто комментарии, парсер их не различает.

``birthdays.txt`` (по умолчанию ``data/schedule/birthdays.txt``)
    - строки вида ``Имя<TAB>DD.MM.YYYY`` (разделителем может быть таб или
      пробелы; дата — последний токен).

Дополнительно вычисляется православная Пасха и связанные с ней праздники.
Календарь рассчитан на 1900–2099: поправка юлианского календаря +13
действует до 2099 года, после чего она станет +14.
"""

from __future__ import annotations

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}$")

#: Последний год, для которого поправка юлианского календаря +13 верна.
EASTER_LAST_YEAR = 2099


@dataclass(frozen=True)
class FloatingHoliday:
    """Плавающий праздник: месяц, неделя (0 = последняя), день недели."""

    month: int
    week: int
    weekday: int
    name: str


@dataclass(frozen=True)
class Birthday:
    """День рождения: имя и дата рождения."""

    name: str
    date: date


@dataclass(frozen=True)
class BirthdayMention:
    """Именинник на конкретную дату."""

    name: str
    age: int


def calculate_easter(year: int) -> date:
    """Дата православной Пасхи (алгоритм Гаусса, сразу в григорианском стиле).

    Поправка юлианского календаря +13 верна до :data:`EASTER_LAST_YEAR`
    (2099) включительно.
    """
    a = year % 19
    b = year % 4
    c = year % 7
    d = (19 * a + 15) % 30
    e = (2 * b + 4 * c + 6 * d + 6) % 7
    f = d + e
    if f <= 26:
        return date(year, 4, 4 + f)
    return date(year, 5, f - 26)


def orthodox_floating(year: int) -> dict[str, date]:
    """Православные праздники, зависящие от даты Пасхи, для заданного года."""
    easter = calculate_easter(year)
    return {
        "Пасха": easter,
        "Красная горка": easter + timedelta(days=7),
        "Радоница": easter + timedelta(days=9),
        "Вербное воскресенье": easter - timedelta(days=7),
        "Вознесение Господне": easter + timedelta(days=39),
        "День Святой Троицы": easter + timedelta(days=49),
        "День Святого Духа": easter + timedelta(days=50),
        "Начало Великого поста": easter - timedelta(days=48),
        "Прощёное воскресенье": easter - timedelta(days=49),
        "Масленица": easter - timedelta(days=55),
    }


def calculate_floating_date(year: int, month: int, week: int, weekday: int) -> date:
    """Дата плавающего праздника.

    :param week: номер недели (1-5) или ``0`` = последняя неделя месяца;
    :param weekday: 0=понедельник … 6=воскресенье.
    """
    if week == 0:
        last_day = calendar.monthrange(year, month)[1]
        last_date = date(year, month, last_day)
        days_diff = (last_date.weekday() - weekday) % 7
        return last_date - timedelta(days=days_diff)

    first_day = date(year, month, 1)
    days_to_add = (weekday - first_day.weekday()) % 7
    first_occurrence = first_day + timedelta(days=days_to_add)
    return first_occurrence + timedelta(weeks=week - 1)


def parse_holiday_file(
    path: Path,
) -> tuple[dict[tuple[int, int], list[str]], list[FloatingHoliday]]:
    """Разбирает ``holidays.txt``.

    :returns: кортеж ``(фиксированные, плавающие)``, где фиксированные — словарь
        ``(месяц, день) -> [названия]``.
    """
    fixed: dict[tuple[int, int], list[str]] = {}
    floating: list[FloatingHoliday] = []

    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            lines = handle.readlines()
    except (OSError, UnicodeError) as exc:
        log.warning("Файл праздников не прочитан (%s): %s", path, exc)
        return fixed, floating

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        date_part, name = parts[0].strip(), parts[1].strip()
        try:
            if date_part.count(":") == 2:
                month_s, week_s, weekday_s = date_part.split(":")
                floating.append(
                    FloatingHoliday(
                        month=int(month_s),
                        week=int(week_s),
                        weekday=int(weekday_s),
                        name=name,
                    )
                )
            elif date_part.count(":") == 1:
                day_s, month_s = date_part.split(":")
                fixed.setdefault((int(month_s), int(day_s)), []).append(name)
        except ValueError:
            log.warning("Не удалось разобрать строку праздника: %r", line)
            continue

    return fixed, floating


def parse_birthday_file(path: Path) -> list[Birthday]:
    """Разбирает ``birthdays.txt`` в список :class:`Birthday`."""
    result: list[Birthday] = []
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            lines = handle.readlines()
    except (OSError, UnicodeError) as exc:
        log.warning("Файл дней рождения не прочитан (%s): %s", path, exc)
        return result

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        date_str = tokens[-1]
        if not _DATE_RE.match(date_str):
            continue
        try:
            birthdate = datetime.strptime(date_str, "%d.%m.%Y").date()
        except ValueError:
            continue
        name = " ".join(tokens[:-1]).strip()
        if name:
            result.append(Birthday(name=name, date=birthdate))
    return result


def holidays_for_date(target: date, holiday_file: Path) -> list[str]:
    """Названия праздников на дату (фиксированные + плавающие + православные)."""
    fixed, floating = parse_holiday_file(holiday_file)
    names = list(fixed.get((target.month, target.day), []))

    for holiday in floating:
        if holiday.month != target.month:
            continue
        try:
            when = calculate_floating_date(
                target.year, holiday.month, holiday.week, holiday.weekday
            )
        except (ValueError, TypeError):
            continue
        if when == target:
            names.append(holiday.name)

    for name, when in orthodox_floating(target.year).items():
        if when == target:
            names.append(name)

    return names


def _birthday_mentions_for_date(
    target: date, birthday_file: Path
) -> list[BirthdayMention]:
    """Именинники на дату с возрастом, в порядке файла."""
    mentions: list[BirthdayMention] = []
    for birthday in parse_birthday_file(birthday_file):
        if birthday.date > target:
            continue
        matches_exact = (birthday.date.month, birthday.date.day) == (
            target.month,
            target.day,
        )
        matches_feb29 = (
            (birthday.date.month, birthday.date.day) == (2, 29)
            and (target.month, target.day) == (2, 28)
            and not calendar.isleap(target.year)
        )
        if not (matches_exact or matches_feb29):
            continue
        age = target.year - birthday.date.year
        if age < 0:
            continue
        mentions.append(BirthdayMention(name=birthday.name, age=age))
    return mentions


def birthdays_for_date(target: date, birthday_file: Path) -> list[str]:
    """Строки вида «N лет отмечает Имя» для именинников на дату."""
    return [
        f"{mention.age} {_age_suffix(mention.age)} отмечает {mention.name}"
        for mention in _birthday_mentions_for_date(target, birthday_file)
    ]


def _age_suffix(age: int) -> str:
    """Склонение слова «год» для возраста."""
    remainder100 = age % 100
    if 11 <= remainder100 <= 19:
        return "лет"
    last = age % 10
    if last == 1:
        return "год"
    if 2 <= last <= 4:
        return "года"
    return "лет"


def _join_names(items: list[str]) -> str:
    """Склеивает имена через запятую и «и» перед последним."""
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " и " + items[-1]


def _format_holidays(prefix: str, names: list[str]) -> str | None:
    """Фраза о праздниках: единственное или множественное число."""
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    if not unique:
        return None
    word = "праздник" if len(unique) == 1 else "праздники"
    return f"{prefix} {word}: {_join_names(unique)}."


def _format_birthday_clause(mentions: list[BirthdayMention]) -> str | None:
    """Фраза о днях рождения без завершающей точки."""
    if not mentions:
        return None
    described = [
        f"{mention.name} — {mention.age} {_age_suffix(mention.age)}"
        for mention in mentions
    ]
    if len(described) == 1:
        return f"день рождения отмечает {described[0]}"
    return f"дни рождения отмечают {_join_names(described)}"


def _format_day(
    prefix: str,
    holidays: list[str],
    birthdays: list[BirthdayMention],
) -> str | None:
    """Фраза о праздниках и днях рождения на один день."""
    holiday_sentence = _format_holidays(prefix, holidays)
    birthday_clause = _format_birthday_clause(birthdays)
    if holiday_sentence and birthday_clause:
        return f"{holiday_sentence} Также {birthday_clause}."
    if holiday_sentence:
        return holiday_sentence
    if birthday_clause:
        return f"{prefix} {birthday_clause}."
    return None


def get_holiday_text(
    holiday_file: Path,
    birthday_file: Path,
    now: datetime | None = None,
    cutoff_hour: int = 12,
) -> str:
    """Готовая фраза о праздниках/днях рождения на сегодня или завтра.

    До ``cutoff_hour`` говорим про сегодняшний день, после — про завтрашний.
    """
    now = now or datetime.now()
    today = now.date()
    tomorrow = today + timedelta(days=1)

    if not holiday_file.is_file() and not birthday_file.is_file():
        log.warning(
            "Файлы праздников и дней рождения не найдены: %s, %s",
            holiday_file,
            birthday_file,
        )
        return ""

    today_holidays = holidays_for_date(today, holiday_file)
    today_birthdays = _birthday_mentions_for_date(today, birthday_file)
    tomorrow_holidays = holidays_for_date(tomorrow, holiday_file)
    tomorrow_birthdays = _birthday_mentions_for_date(tomorrow, birthday_file)

    if now.hour < cutoff_hour:
        text = _format_day("Сегодня", today_holidays, today_birthdays)
        if text is None:
            return "Сегодня праздников и дней рождения нет."
        return text

    tomorrow_text = _format_day("Завтра", tomorrow_holidays, tomorrow_birthdays)
    if tomorrow_text:
        if today_birthdays:
            today_clause = _format_birthday_clause(today_birthdays)
            return f"Сегодня {today_clause}. {tomorrow_text}"
        return tomorrow_text

    today_text = _format_day("Сегодня", today_holidays, today_birthdays)
    if today_text is not None:
        return today_text

    return "Завтра праздников и дней рождения нет."
