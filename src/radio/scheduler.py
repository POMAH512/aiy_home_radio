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

Контракт срабатывания (окно догона):

- событие играется один раз в сутки, если очередной :meth:`Scheduler.poll`
  попал в окно ``[due, due + catch_up_minutes]``, где ``due`` — время из
  расписания на сегодняшнюю локальную дату;
- звуковые образцы (не ``weather``/``holiday``), наступление которых было ДО
  старта сервиса, не догоняются: иначе куранты/сигнал повторяются после
  каждого рестарта. Текстовые объявления догоняются всегда;
- опрос раньше ``due`` событие не трогает;
- если опрос опоздал сильнее окна, событие НЕ играется, а в лог один раз за
  сутки пишется WARNING об опоздании (без повторов каждые 30 секунд);
- граница суток: событие 23:58, опрошенное в 00:03, считается «вчерашним», но
  всё ещё попадает в окно и срабатывает. Дедупликация ведётся по дате
  наступления (вчерашней), а не по дате опроса;
- ``catch_up_minutes == 0`` — прежнее строгое поведение: только совпадение
  ``HH:MM`` (без окна и без предупреждений о пропуске);
- отметка «сработало» ставится НЕ в :meth:`Scheduler.poll`, а отдельно, через
  :meth:`Scheduler.mark_fired` — только после успешного проигрывания. Сбой
  воспроизведения оставляет событие несработавшим, и следующий опрос в
  пределах окна повторит попытку.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

#: Ключевые слова-действия.
ACTION_WEATHER = "weather"
ACTION_HOLIDAY = "holiday"
_HOLIDAY_ALIASES = frozenset({"holiday", "holyday"})

#: Окно догона по умолчанию и его допустимые границы, минуты.
DEFAULT_CATCH_UP_MINUTES = 15
MAX_CATCH_UP_MINUTES = 180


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
    """Отслеживает наступление событий расписания (окно догона + дедуп по дню)."""

    def __init__(
        self,
        entries: List[ScheduleEntry],
        cooldown: float = 61.0,
        clock: Callable[[], float] = time.monotonic,
        catch_up_minutes: int = DEFAULT_CATCH_UP_MINUTES,
        started_at: Optional[datetime] = None,
    ) -> None:
        self.entries = list(entries)
        self.cooldown = cooldown
        self._clock = clock
        self._last_ts = 0.0
        #: Момент старта сервиса. Пропуски, случившиеся ДО него, не считаются
        #: нашими: без этого каждый рестарт писал бы WARNING за все события
        #: сегодняшнего дня, которые прошли, пока сервис не работал.
        self.started_at = started_at
        #: ``(дата наступления, индекс события)`` — успешно отработавшие.
        self._fired: Dict[Tuple[date, int], None] = {}
        #: ``(дата наступления, индекс события)`` — о пропуске уже предупредили.
        self._missed: Dict[Tuple[date, int], None] = {}
        #: Даты наступления для событий, возвращённых последним :meth:`poll`.
        self._due_dates: Dict[int, date] = {}
        self.catch_up_minutes = _normalise_catch_up(catch_up_minutes)

    @property
    def _window(self) -> timedelta:
        """Окно догона как ``timedelta``."""
        return timedelta(minutes=self.catch_up_minutes)

    def poll(self, now: Optional[datetime] = None) -> List[ScheduleEntry]:
        """Возвращает события, которые пора обработать сейчас.

        Событие попадает в результат, если опрос оказался в окне
        ``[due, due + catch_up_minutes]``, событие ещё не отмечено как
        сработавшее за эту дату и выдержан общий кулдаун. За один вызов
        возвращается не более одного события — как и раньше, объявления не
        склеиваются вплотную.

        Метод НЕ ставит отметку «сработало»: это делает вызывающий код через
        :meth:`mark_fired` после успешного воспроизведения. Поэтому при сбое
        проигрывания следующий опрос в пределах окна вернёт событие снова.

        Слишком старое событие (опоздание больше окна) не возвращается; о нём
        один раз за сутки пишется WARNING. При ``catch_up_minutes == 0``
        действует прежнее правило точного совпадения ``HH:MM``.
        """
        now = now or datetime.now()
        today = now.date()
        self._due_dates.clear()
        due: List[ScheduleEntry] = []

        for index, entry in enumerate(self.entries):
            if self.catch_up_minutes <= 0:
                # Прежнее поведение: только точное совпадение HH:MM.
                if entry.time_str != now.strftime("%H:%M"):
                    continue
                due_date = today
            else:
                info = self._due_info(entry, now)
                if info is None:
                    continue
                due_date, lateness = info
                if (
                    lateness > timedelta(0)
                    and not entry.is_weather
                    and not entry.is_holiday
                    and not self._was_running_at(now - lateness)
                ):
                    # Звуковой образец, наступление которого было ДО старта
                    # сервиса, не догоняем: иначе куранты/сигнал повторяются
                    # после каждого рестарта. Текстовые объявления
                    # (weather/holiday) по-прежнему догоняются, и о таком
                    # пропуске не предупреждаем — событие не наше.
                    continue
                key = (due_date, index)
                if key in self._fired:
                    continue
                if lateness > self._window:
                    if self._was_running_at(now - lateness):
                        self._warn_missed(entry, index, due_date, lateness)
                    continue

            key = (due_date, index)
            if key in self._fired:
                continue
            if (self._clock() - self._last_ts) < self.cooldown:
                continue
            self._due_dates[index] = due_date
            due.append(entry)
            break

        self._prune(today)
        return due

    def mark_fired(
        self, entry: ScheduleEntry, now: Optional[datetime] = None
    ) -> None:
        """Отмечает событие сработавшим за его дату наступления.

        Вызывается ТОЛЬКО после успешного проигрывания. ``now`` нужен лишь
        как запасной источник даты, если событие не было возвращено последним
        :meth:`poll` (обычно дата запоминается в ``poll``).
        """
        now = now or datetime.now()
        index = self._index_of(entry)
        if index is None:
            return

        due_date = self._due_dates.get(index)
        if due_date is None:
            info = None
            if self.catch_up_minutes > 0:
                info = self._due_info(entry, now)
            due_date = info[0] if info is not None else now.date()

        self._fired[(due_date, index)] = None
        self._last_ts = self._clock()
        # Чистим относительно даты наступления: при опросе с явным ``now``
        # (тесты, ручной вызов) реальная дата может быть другой.
        self._prune(due_date)

    def _due_info(
        self, entry: ScheduleEntry, now: datetime
    ) -> Optional[Tuple[date, timedelta]]:
        """Возвращает ``(дата наступления, опоздание)`` или ``None``.

        Если сегодняшнее время ещё впереди, проверяется вчерашнее наступление
        (граница суток): опоздание считается от него, дата — вчерашняя.
        """
        parsed = _parse_hhmm(entry.time_str)
        if parsed is None:
            return None
        hours, minutes = parsed
        due_today = now.replace(
            hour=hours, minute=minutes, second=0, microsecond=0
        )
        if due_today <= now:
            return now.date(), now - due_today

        due_yesterday = due_today - timedelta(days=1)
        lateness = now - due_yesterday
        if lateness <= self._window:
            return due_yesterday.date(), lateness
        return None

    def _was_running_at(self, moment: datetime) -> bool:
        """Работал ли сервис в момент ``moment`` (``started_at`` не задан — да)."""
        if self.started_at is None:
            return True
        return moment >= self.started_at

    def _warn_missed(
        self, entry: ScheduleEntry, index: int, due_date: date, lateness: timedelta
    ) -> None:
        """Пишет WARNING о пропуске — не более одного раза за дату наступления."""
        key = (due_date, index)
        if key in self._missed:
            return
        self._missed[key] = None
        minutes = int(lateness.total_seconds() // 60)
        log.warning(
            "Расписание: событие %s пропущено, опоздание %d мин",
            entry.time_str,
            minutes,
        )

    def _index_of(self, entry: ScheduleEntry) -> Optional[int]:
        """Индекс события в ``entries`` (сначала по идентичности объекта)."""
        for index, candidate in enumerate(self.entries):
            if candidate is entry:
                return index
        try:
            return self.entries.index(entry)
        except ValueError:
            return None

    def _prune(self, today: date) -> None:
        """Убирает отметки старше вчерашней даты.

        Вчерашние даты нужны для событий у границы суток (23:58 -> 00:03).
        """
        oldest = today - timedelta(days=1)
        self._fired = {
            key: value for key, value in self._fired.items() if key[0] >= oldest
        }
        self._missed = {
            key: value for key, value in self._missed.items() if key[0] >= oldest
        }

    def reset(self) -> None:
        """Сбрасывает историю срабатываний (для тестов/перезапуска)."""
        self._fired.clear()
        self._missed.clear()
        self._due_dates.clear()
        self._last_ts = 0.0


def _parse_hhmm(value: str) -> Optional[Tuple[int, int]]:
    """Разбирает ``HH:MM`` в ``(часы, минуты)``; невалидное -> ``None``."""
    try:
        hours_text, minutes_text = value.split(":")
        hours, minutes = int(hours_text), int(minutes_text)
    except (AttributeError, ValueError):
        return None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours, minutes


def _normalise_catch_up(value: object) -> int:
    """Приводит окно догона к int в границах ``0..MAX_CATCH_UP_MINUTES``."""
    try:
        minutes = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_CATCH_UP_MINUTES
    return max(0, min(MAX_CATCH_UP_MINUTES, minutes))
