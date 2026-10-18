"""Тесты расписания: разбор ``schedule.txt``, разрешение звуков и пути конфига.

``resolve_sound`` отображает действие расписания в образец внутри
``paths.sounds_dir``: имя берётся как есть либо с расширением ``.mp3``;
legacy-абсолютный путь сводится к имени файла; ключевые слова и отсутствующие
файлы дают ``None``. Отдельно проверяются производные пути конфига
(``schedule_dir`` -> три файла) и переопределение через окружение.
"""

from __future__ import annotations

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
    # Каталог вообще не существует — тоже None, без исключения.
    assert scheduler.resolve_sound("nope", tmp_path / "нет_каталога") is None


def test_resolve_sound_keywords_return_none(tmp_path) -> None:
    """Ключевые слова weather/holiday/holyday — не звуки."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    for action in ("weather", "holiday", "holyday", "WEATHER", " Holiday "):
        assert scheduler.resolve_sound(action, sounds) is None


def test_resolve_sound_empty_returns_none(tmp_path) -> None:
    """Пустое действие — ``None``."""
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
    """По умолчанию каталог расписания — ``data/schedule`` и три файла в нём."""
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
