"""Тесты расписания: разбор ``schedule.txt``, разрешение звуков и пути конфига.

``resolve_sound`` отображает действие расписания в образец внутри
``paths.sounds_dir``: имя берётся как есть либо с расширением ``.mp3``;
legacy-абсолютный путь сводится к имени файла; ключевые слова и отсутствующие
файлы дают ``None``. Отдельно проверяются производные пути конфига
(``schedule_dir`` -> три файла) и переопределение через окружение.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from radio import scheduler
from radio.config import PROJECT_ROOT, load_config


def _write(path: Path, text: str) -> None:
    """Пишет текст в файл в UTF-8."""
    path.write_text(text, encoding="utf-8")


# --- resolve_sound ------------------------------------------------------

def test_resolve_sound_bare_name_found(tmp_path) -> None:
    """Имя без расширения находится как ``<имя>.mp3`` в sounds_dir."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    _write(sounds / "08.mp3", "")
    resolved = scheduler.resolve_sound("08", sounds)
    assert resolved == sounds / "08.mp3"
    assert resolved is not None and resolved.is_file()


def test_resolve_sound_explicit_mp3(tmp_path) -> None:
    """Имя с явным ``.mp3`` возвращается как есть."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    _write(sounds / "xvatit.mp3", "")
    resolved = scheduler.resolve_sound("xvatit.mp3", sounds)
    assert resolved == sounds / "xvatit.mp3"


def test_resolve_sound_legacy_absolute_path_uses_basename(tmp_path) -> None:
    """Legacy-абсолютный путь сводится к имени файла внутри sounds_dir."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    _write(sounds / "08.mp3", "")
    resolved = scheduler.resolve_sound(
        "/home/pi/internet_radio/sounds/08.mp3", sounds
    )
    assert resolved == sounds / "08.mp3"


def test_resolve_sound_missing_returns_none_without_raising(tmp_path) -> None:
    """Отсутствующий файл (и каталог) не приводит к исключению."""
    sounds = tmp_path / "empty_sounds"
    sounds.mkdir()
    assert scheduler.resolve_sound("nope", sounds) is None
    # Каталог вообще не существует - тоже None, без исключения.
    assert scheduler.resolve_sound("nope", tmp_path / "нет_каталога") is None


def test_resolve_sound_keywords_return_none(tmp_path) -> None:
    """Ключевые слова weather/holiday/holyday - не звуки."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    for action in ("weather", "holiday", "holyday", "WEATHER", " Holiday "):
        assert scheduler.resolve_sound(action, sounds) is None


def test_resolve_sound_empty_returns_none(tmp_path) -> None:
    """Пустое действие - ``None``."""
    assert scheduler.resolve_sound("", tmp_path) is None
    assert scheduler.resolve_sound("   ", tmp_path) is None


# --- parse_schedule (поведение не менялось) -----------------------------

def test_parse_schedule_pairs_skips_comments_and_tail(tmp_path) -> None:
    """Чередование время/действие; комментарии и непарный хвост отброшены."""
    path = tmp_path / "schedule.txt"
    _write(
        path,
        "# расписание\n"
        "08:00\n"
        "08.mp3\n"
        "\n"
        "08:35\n"
        "holyday\n"
        "11:55\n"
        "weather\n"
        "16:55\n",  # непарный хвост
    )
    entries = scheduler.parse_schedule(path)
    assert [(e.time_str, e.action) for e in entries] == [
        ("08:00", "08.mp3"),
        ("08:35", "holyday"),
        ("11:55", "weather"),
    ]
    assert entries[0].is_weather is False
    assert entries[1].is_holiday is True
    assert entries[2].is_weather is True


# --- config: schedule_dir и производные файлы ---------------------------

def test_config_schedule_dir_defaults(tmp_path) -> None:
    """По умолчанию каталог расписания - ``data/schedule`` и три файла в нём."""
    cfg = load_config(tmp_path / "нет.yaml")
    schedule_dir = PROJECT_ROOT / "data" / "schedule"
    assert cfg.paths.schedule_dir == schedule_dir
    assert cfg.paths.schedule_file == schedule_dir / "schedule.txt"
    assert cfg.paths.holiday_file == schedule_dir / "holidays.txt"
    assert cfg.paths.birthday_file == schedule_dir / "birthdays.txt"


def test_config_files_derived_from_schedule_dir(tmp_path) -> None:
    """Явный ``schedule_dir`` в yaml задаёт каталог для трёх файлов."""
    path = tmp_path / "config.yaml"
    path.write_text("paths:\n  schedule_dir: mysched\n", encoding="utf-8")
    cfg = load_config(path)
    schedule_dir = PROJECT_ROOT / "mysched"
    assert cfg.paths.schedule_dir == schedule_dir
    assert cfg.paths.schedule_file == schedule_dir / "schedule.txt"
    assert cfg.paths.holiday_file == schedule_dir / "holidays.txt"
    assert cfg.paths.birthday_file == schedule_dir / "birthdays.txt"


def test_config_explicit_file_wins_over_schedule_dir(tmp_path) -> None:
    """Явный файл в yaml имеет приоритет над производным от schedule_dir."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "paths:\n"
        "  schedule_dir: mysched\n"
        "  holiday_file: custom/myholidays.txt\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.paths.schedule_dir == PROJECT_ROOT / "mysched"
    assert cfg.paths.holiday_file == PROJECT_ROOT / "custom" / "myholidays.txt"
    # Остальные файлы по-прежнему выводятся из schedule_dir.
    assert cfg.paths.schedule_file == PROJECT_ROOT / "mysched" / "schedule.txt"
    assert cfg.paths.birthday_file == PROJECT_ROOT / "mysched" / "birthdays.txt"


def test_config_schedule_dir_env_override(tmp_path, monkeypatch) -> None:
    """``RADIO_SCHEDULE_DIR`` переопределяет каталог и производные файлы."""
    target = tmp_path / "env_sched"
    monkeypatch.setenv("RADIO_SCHEDULE_DIR", str(target))
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.paths.schedule_dir == target
    assert cfg.paths.schedule_file == target / "schedule.txt"
    assert cfg.paths.holiday_file == target / "holidays.txt"
    assert cfg.paths.birthday_file == target / "birthdays.txt"


def test_config_file_env_wins_over_schedule_dir_env(tmp_path, monkeypatch) -> None:
    """Явная переменная файла приоритетнее производной от RADIO_SCHEDULE_DIR."""
    target = tmp_path / "env_sched"
    explicit = tmp_path / "my_holidays.txt"
    monkeypatch.setenv("RADIO_SCHEDULE_DIR", str(target))
    monkeypatch.setenv("RADIO_HOLIDAY_FILE", str(explicit))
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.paths.schedule_dir == target
    assert cfg.paths.holiday_file == explicit
    assert cfg.paths.schedule_file == target / "schedule.txt"


def test_config_yaml_file_wins_over_schedule_dir_env(tmp_path, monkeypatch) -> None:
    """Явный файл из yaml не переопределяется ``RADIO_SCHEDULE_DIR``."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "paths:\n  holiday_file: custom/yaml_holidays.txt\n", encoding="utf-8"
    )
    target = tmp_path / "env_sched"
    monkeypatch.setenv("RADIO_SCHEDULE_DIR", str(target))
    cfg = load_config(path)
    assert cfg.paths.schedule_dir == target
    assert cfg.paths.holiday_file == PROJECT_ROOT / "custom" / "yaml_holidays.txt"
    assert cfg.paths.schedule_file == target / "schedule.txt"


# --- Scheduler: окно догона и контракт «сработало после успеха» ---------

def _make_scheduler(entries, catch_up: int = 15) -> scheduler.Scheduler:
    """Планировщик без кулдауна (он проверяется отдельно)."""
    return scheduler.Scheduler(
        entries, cooldown=0.0, clock=lambda: 0.0, catch_up_minutes=catch_up
    )


def _poll_and_fire(
    sched: scheduler.Scheduler, now: datetime
) -> list[scheduler.ScheduleEntry]:
    """Опрос + отметка об успехе (так делает воркер после проигрывания)."""
    due = sched.poll(now)
    for entry in due:
        sched.mark_fired(entry)
    return due


def test_long_ticks_fire_event_exactly_once() -> None:
    """08:00:59, 08:01:01 и 08:12: событие 08:01 срабатывает ровно один раз."""
    entry = scheduler.ScheduleEntry("08:01", "weather")
    sched = _make_scheduler([entry])

    assert _poll_and_fire(sched, datetime(2026, 10, 17, 8, 0, 59)) == []
    assert _poll_and_fire(sched, datetime(2026, 10, 17, 8, 1, 1)) == [entry]
    # Долгий такт (SFTP/погода) не должен давать повтор.
    assert _poll_and_fire(sched, datetime(2026, 10, 17, 8, 12, 0)) == []


def test_event_fires_when_late_within_window() -> None:
    """Событие 08:00, первый опрос 08:07, окно 15 мин - срабатывает."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = _make_scheduler([entry], catch_up=15)

    assert sched.poll(datetime(2026, 10, 17, 8, 7, 0)) == [entry]


def test_event_too_late_for_small_window_warns(caplog) -> None:
    """Окно 3 мин, опрос 08:07 - не играем, пишем WARNING об опоздании."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = _make_scheduler([entry], catch_up=3)

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        assert sched.poll(datetime(2026, 10, 17, 8, 7, 0)) == []

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "08:00" in message and "пропущено" in message and "7 мин" in message
        for message in messages
    )


def test_missed_before_start_is_not_warned(caplog) -> None:
    """События, прошедшие до старта сервиса, не считаются нашим пропуском."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = scheduler.Scheduler(
        [entry],
        cooldown=0.0,
        clock=lambda: 0.0,
        catch_up_minutes=15,
        started_at=datetime(2026, 10, 17, 12, 0, 0),
    )

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        assert sched.poll(datetime(2026, 10, 17, 20, 38, 0)) == []

    assert not [r for r in caplog.records if "пропущено" in r.getMessage()]


def test_missed_after_start_is_warned(caplog) -> None:
    """Событие, ставшее просроченным уже при работающем сервисе, - предупреждаем."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = scheduler.Scheduler(
        [entry],
        cooldown=0.0,
        clock=lambda: 0.0,
        catch_up_minutes=15,
        started_at=datetime(2026, 10, 17, 7, 0, 0),
    )

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        assert sched.poll(datetime(2026, 10, 17, 8, 40, 0)) == []

    messages = [record.getMessage() for record in caplog.records]
    assert any("08:00" in message and "пропущено" in message for message in messages)


def test_missed_warning_logged_once_per_day(caplog) -> None:
    """Опоздание 40 мин: не играем и предупреждаем один раз за сутки."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = _make_scheduler([entry], catch_up=15)

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        assert sched.poll(datetime(2026, 10, 17, 8, 40, 0)) == []
        assert sched.poll(datetime(2026, 10, 17, 8, 41, 0)) == []

    warnings = [
        record.getMessage()
        for record in caplog.records
        if "пропущено" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "40 мин" in warnings[0]


def test_midnight_event_fires_after_date_change() -> None:
    """Событие 23:58, опрос 00:03 - срабатывает как «вчерашнее», один раз."""
    entry = scheduler.ScheduleEntry("23:58", "weather")
    sched = _make_scheduler([entry], catch_up=15)

    assert sched.poll(datetime(2026, 10, 19, 0, 3, 0)) == [entry]
    sched.mark_fired(entry)
    # Всё ещё в окне, но событие уже отработало за вчерашнюю дату.
    assert sched.poll(datetime(2026, 10, 19, 0, 10, 0)) == []
    # Новое наступление сегодня вечером - снова можно.
    assert sched.poll(datetime(2026, 10, 19, 23, 59, 0)) == [entry]


def test_failed_playback_repeats_only_inside_window() -> None:
    """Без mark_fired (сбой) опрос в окне повторяет, вне окна - уже нет."""
    entry = scheduler.ScheduleEntry("08:00", "weather")
    sched = _make_scheduler([entry], catch_up=15)

    assert sched.poll(datetime(2026, 10, 17, 8, 5, 0)) == [entry]
    # Сбой проигрывания: отметки нет, следующий опрос в окне повторяет.
    assert sched.poll(datetime(2026, 10, 17, 8, 6, 0)) == [entry]
    # Опоздание больше окна: попытки нет.
    assert sched.poll(datetime(2026, 10, 17, 8, 20, 0)) == []


def test_zero_catch_up_matches_exact_hh_mm(caplog) -> None:
    """catch_up_minutes=0 - прежнее точное совпадение HH:MM, без WARNING."""
    entry = scheduler.ScheduleEntry("08:00", "weather")

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        exact_minute = _make_scheduler([entry], catch_up=0)
        assert exact_minute.poll(datetime(2026, 10, 17, 8, 0, 59)) == [entry]

        later = _make_scheduler([entry], catch_up=0)
        assert later.poll(datetime(2026, 10, 17, 8, 1, 0)) == []

    assert not [r for r in caplog.records if "пропущено" in r.getMessage()]


# --- Scheduler: звуковые образцы не догоняются после рестарта ------------

def test_sound_before_start_is_not_caught_up(caplog) -> None:
    """Старт 10:09, звук 10:00 - не возвращается (куранты не повторяются)."""
    entry = scheduler.ScheduleEntry("10:00", "bombombom.mp3")
    sched = scheduler.Scheduler(
        [entry],
        cooldown=0.0,
        clock=lambda: 0.0,
        catch_up_minutes=15,
        started_at=datetime(2026, 10, 17, 10, 9, 0),
    )

    with caplog.at_level(logging.WARNING, logger="radio.scheduler"):
        assert sched.poll(datetime(2026, 10, 17, 10, 9, 0)) == []

    # Это не наш пропуск: WARNING о пропуске не пишем.
    assert not [r for r in caplog.records if "пропущено" in r.getMessage()]


def test_sound_live_fire_is_returned() -> None:
    """Сервис работал с 09:50, опрос ровно в 10:00 - событие играется."""
    entry = scheduler.ScheduleEntry("10:00", "bombombom.mp3")
    sched = scheduler.Scheduler(
        [entry],
        cooldown=0.0,
        clock=lambda: 0.0,
        catch_up_minutes=15,
        started_at=datetime(2026, 10, 17, 9, 50, 0),
    )

    assert sched.poll(datetime(2026, 10, 17, 10, 0, 0)) == [entry]


def test_weather_before_start_is_still_caught_up() -> None:
    """Старт 10:09, погода 10:00 - объявление по-прежнему догоняется."""
    entry = scheduler.ScheduleEntry("10:00", "weather")
    sched = scheduler.Scheduler(
        [entry],
        cooldown=0.0,
        clock=lambda: 0.0,
        catch_up_minutes=15,
        started_at=datetime(2026, 10, 17, 10, 9, 0),
    )

    assert sched.poll(datetime(2026, 10, 17, 10, 9, 0)) == [entry]


# --- config: autoplay.catch_up_minutes ----------------------------------

def test_config_catch_up_minutes_default(tmp_path) -> None:
    """По умолчанию окно догона - 15 минут."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.autoplay.catch_up_minutes == 15


def test_config_catch_up_minutes_clamped(tmp_path) -> None:
    """Значение из yaml ограничивается диапазоном 0..180."""
    path = tmp_path / "config.yaml"
    path.write_text("autoplay:\n  catch_up_minutes: 300\n", encoding="utf-8")
    assert load_config(path).autoplay.catch_up_minutes == 180

    path.write_text("autoplay:\n  catch_up_minutes: -5\n", encoding="utf-8")
    assert load_config(path).autoplay.catch_up_minutes == 0
