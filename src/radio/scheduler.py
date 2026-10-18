"""Расписание объявлений из ``schedule.txt``.

Формат файла — чередование строк: время ``HH:MM`` и действие. Действие — это
либо ключевое слово (``weather`` — погода, ``holiday``/``holyday`` — праздники
и дни рождения), либо ИМЯ звукового файла-образца, которое разрешается внутри
каталога ``paths.sounds_dir``. Абсолютные пути в расписании не используются:
legacy-путь вида ``/home/pi/internet_radio/sounds/08.mp3`` сводится к имени
``08.mp3`` функцией :func:`resolve_sound`.

Планировщик не блокирует вызывающий код: метод :meth:`Scheduler.poll`
возвращает события, которые пора обработать, с учётом дедупликации (не чаще
раза в сутки на событие) и общего «кулдауна» между объявлениями.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

#: Ключевые слова-действия.
ACTION_WEATHER = "weather"
ACTION_HOLIDAY = "holiday"
_HOLIDAY_ALIASES = frozenset({"holiday", "holyday"})


@dataclass(frozen=True)
class ScheduleEntry:
    """Одно событие расписания."""

    time_str: str  # "HH:MM"
    action: str  # путь к звуку либо ключевое слово

    @property
    def is_weather(self) -> bool:
        """Действие — озвучка погоды."""
        return self.action.lower() == ACTION_WEATHER

    @property
    def is_holiday(self) -> bool:
        """Действие — озвучка праздников/дней рождения."""
        return self.action.lower() in _HOLIDAY_ALIASES


def parse_schedule(path: Path) -> List[ScheduleEntry]:
    """Разбирает ``schedule.txt`` в список :class:`ScheduleEntry`.

    Пары «время/действие» читаются по порядку; непарный хвост отбрасывается.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = [line.strip() for line in handle.readlines()]
    except FileNotFoundError:
        log.warning("Файл расписания не найден: %s", path)
        return []
    except OSError as exc:
        log.warning("Файл расписания не прочитан (%s): %s", path, exc)
        return []

    lines = [line for line in lines if line and not line.startswith("#")]
    entries: List[ScheduleEntry] = []
    for index in range(0, len(lines) - 1, 2):
        time_str = lines[index]
        action = lines[index + 1]
        if not _is_time(time_str):
            log.warning("Пропущено некорректное время в расписании: %r", time_str)
            continue
        entries.append(ScheduleEntry(time_str=time_str, action=action))
    return entries


def resolve_sound(action: str, sounds_dir: Path) -> Optional[Path]:
    """Разрешает действие расписания в путь к звуковому файлу.

    Ключевые слова (``weather``, ``holiday``/``holyday``) звуком не являются —
    для них возвращается ``None``. Иначе от действия отбрасывается каталог
    (legacy-путь ``/home/pi/internet_radio/sounds/08.mp3`` -> ``08.mp3``) и
    имя ищется внутри ``sounds_dir``: сначала как есть, затем с добавленным
    расширением ``.mp3``. Если файл не найден — предупреждение в лог и ``None``.

    :param action: действие из :class:`ScheduleEntry`.
    :param sounds_dir: каталог образцов (обычно ``paths.sounds_dir``).
    """
    name = (action or "").strip()
    if not name:
        return None
    if name.lower() in _HOLIDAY_ALIASES or name.lower() == ACTION_WEATHER:
        return None

    base = Path(name).name
    if not base:
        return None

    directory = Path(sounds_dir)
    for candidate in (directory / base, directory / f"{base}.mp3"):
        if candidate.is_file():
            return candidate

    log.warning("Звук объявления не найден: %s (каталог %s)", base, directory)
    return None


def _is_time(value: str) -> bool:
    """Проверяет формат ``HH:MM``."""
    if len(value) != 5 or value[2] != ":":
        return False
    try:
        hours, minutes = value.split(":")
        return 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59
    except ValueError:
        return False


class Scheduler:
    """Отслеживает наступление событий расписания."""

    def __init__(
        self,
        entries: List[ScheduleEntry],
        cooldown: float = 61.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.entries = list(entries)
        self.cooldown = cooldown
        self._clock = clock
        self._last_ts = 0.0
        #: ``(дата, индекс события)`` — уже сработавшие сегодня.
        self._fired: Dict[Tuple[date, int], None] = {}

    def poll(self, now: Optional[datetime] = None) -> List[ScheduleEntry]:
        """Возвращает события, которые нужно обработать сейчас.

        Учитывает совпадение ``HH:MM``, дедупликацию по дню и общий кулдаун.
        """
        now = now or datetime.now()
        current_time = now.strftime("%H:%M")
        today = now.date()
        due: List[ScheduleEntry] = []

        for index, entry in enumerate(self.entries):
            if entry.time_str != current_time:
                continue
            key = (today, index)
            if key in self._fired:
                continue
            if (self._clock() - self._last_ts) < self.cooldown:
                continue
            self._fired[key] = None
            self._last_ts = self._clock()
            due.append(entry)

        if due:
            self._prune(today)
        return due

    def _prune(self, today: date) -> None:
        """Убирает из памяти отметки прошедших дней."""
        self._fired = {key: value for key, value in self._fired.items() if key[0] == today}

    def reset(self) -> None:
        """Сбрасывает историю срабатываний (для тестов/перезапуска)."""
        self._fired.clear()
        self._last_ts = 0.0
