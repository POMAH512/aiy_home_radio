"""Праздники и дни рождения в legacy-форматах.

``holidays.txt`` (по умолчанию ``data/schedule/holidays.txt``)
    - фиксированные даты: ``DD:MM Название`` (например ``07:01 Рождество``);
    - плавающие: ``M:W:D Название``, где ``M`` — месяц (1-12), ``W`` — неделя
      (1-5, либо ``0`` = последняя), ``D`` — день недели (0=Пн … 6=Вс);
    - строки, начинающиеся с ``#``, игнорируются.

``birthdays.txt`` (по умолчанию ``data/schedule/birthdays.txt``)
    - строки вида ``Имя<TAB>DD.MM.YYYY`` (разделителем может быть таб или
      пробелы; дата — последний токен).

Дополнительно вычисляется православная Пасха и связанные с ней праздники.
"""

from __future__ import annotations

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}$")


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


def calculate_easter(year: int) -> date:
    """Дата православной Пасхи (алгоритм Гаусса, сразу в григорианском стиле)."""
    a = year % 19
    b = year % 4
    c = year % 7
    d = (19 * a + 15) % 30
    e = (2 * b + 4 * c + 6 * d + 6) % 7
    f = d + e
    if f <= 26:
        return date(year, 4, 4 + f)
    return date(year, 5, f - 26)


def orthodox_floating(year: int) -> Dict[str, date]:
    """Православные праздники, зависящие от даты Пасхи, для заданного года."""
    easter = calculate_easter(year)
    return {
        "Пасха": easter,
        "Вербное воскресенье": easter - timedelta(days=7),
        "Вознесение Господне": easter + timedelta(days=39),
        "День Святой Троицы": easter + timedelta(days=49),
        "День Святого Духа": easter + timedelta(days=50),
        "Начало Великого поста": easter - timedelta(days=48),
        "Прощёное воскресенье": easter - timedelta(days=49),
        "Масленица": easter - timedelta(days=56),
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
) -> Tuple[Dict[Tuple[int, int], List[str]], List[FloatingHoliday]]:
    """Разбирает ``holidays.txt``.

    :returns: кортеж ``(фиксированные, плавающие)``, где фиксированные — словарь
        ``(месяц, день) -> [названия]``.
    """
    fixed: Dict[Tuple[int, int], List[str]] = {}
    floating: List[FloatingHoliday] = []

    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except FileNotFoundError:
        log.warning("Файл праздников не найден: %s", path)
        return fixed, floating
    except OSError as exc:
        log.warning("Файл праздников не прочитан (%s): %s", path, exc)
        return fixed, floating

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(" ", 1)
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


def parse_birthday_file(path: Path) -> List[Birthday]:
    """Разбирает ``birthdays.txt`` в список :class:`Birthday`."""
    result: List[Birthday] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except FileNotFoundError:
        log.warning("Файл дней рождения не найден: %s", path)
        return result
    except OSError as exc:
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


def holidays_for_date(target: date, holiday_file: Path) -> List[str]:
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
            names.append(f"{name} (православный)")

    return names


def birthdays_for_date(target: date, birthday_file: Path) -> List[str]:
    """Строки вида «N лет отмечает Имя» для именинников на дату."""
    result = []
    for birthday in parse_birthday_file(birthday_file):
        if (birthday.date.month, birthday.date.day) != (target.month, target.day):
            continue
        age = target.year - birthday.date.year
        result.append(f"{age} {_age_suffix(age)} отмечает {birthday.name}")
    return result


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


def _join_names(items: List[str]) -> str:
    """Склеивает имена через запятую и «и» перед последним."""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " и " + items[-1]


def get_holiday_text(
    holiday_file: Path,
    birthday_file: Path,
    now: Optional[datetime] = None,
    cutoff_hour: int = 12,
) -> str:
    """Готовая фраза о праздниках/днях рождения на сегодня или завтра.

    До ``cutoff_hour`` говорим про сегодняшний день, после — про завтрашний.
    """
    now = now or datetime.now()
    if now.hour < cutoff_hour:
        target = now.date()
        day_prefix = "Сегодня"
    else:
        target = (now + timedelta(days=1)).date()
        day_prefix = "Завтра"

    holidays = holidays_for_date(target, holiday_file)
    birthdays = birthdays_for_date(target, birthday_file)

    if holidays and birthdays:
        return (
            f"{day_prefix} праздник: {', '.join(holidays)}. "
            f"Также {_join_names(birthdays)}."
        )
    if holidays:
        return f"{day_prefix} праздник: {', '.join(holidays)}."
    if birthdays:
        return f"{day_prefix} {_join_names(birthdays)}."
    return f"{day_prefix} праздников и дней рождения нет."
