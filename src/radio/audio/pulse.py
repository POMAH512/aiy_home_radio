"""Чистый разбор вывода PulseAudio (``pactl``)."""

from __future__ import annotations

import os
import re
from typing import Optional

#: Громкость в процентах из вывода ``pactl``.
_VOLUME_RE = re.compile(r"(\d+)%")

#: Заголовок блока sink-input в выводе ``pactl list sink-inputs``.
_SINK_INPUT_RE = re.compile(r"Sink Input #(\d+)")


def parse_sink_input_index(text: str, app_name: str) -> Optional[int]:
    """Индекс sink-input с ``application.name == app_name`` (или ``None``).

    Разбирает вывод ``pactl list sink-inputs``: блоки разделены заголовками
    ``Sink Input #<idx>``; ищем блок, в котором встречается строка
    ``application.name = "<app_name>"``.
    """
    if not app_name:
        return None
    marker = f'"{app_name}"'
    current: Optional[int] = None
    for line in (text or "").splitlines():
        header = _SINK_INPUT_RE.search(line)
        if header:
            current = int(header.group(1))
            continue
        if current is None:
            continue
        if "application.name" in line and marker in line:
            return current
    return None


def parse_sink_input_volume(text: str, index: int) -> Optional[int]:
    """Громкость sink-input ``index`` в процентах (или ``None``).

    Разбирает вывод ``pactl list sink-inputs`` (C-локаль: заголовок
    ``Sink Input #<n>``). Возвращает процент из ПЕРВОЙ строки нужного блока,
    начинающейся (в нижнем регистре, без пробелов) с ``volume:``. ``None`` —
    блока с таким индексом нет либо в нём нет строки громкости.
    """
    current: Optional[int] = None
    for line in (text or "").splitlines():
        header = _SINK_INPUT_RE.search(line)
        if header:
            current = int(header.group(1))
            continue
        if current != index:
            continue
        stripped = line.strip().lower()
        if stripped.startswith("volume:"):
            match = _VOLUME_RE.search(line)
            if match:
                return int(match.group(1))
    return None


def c_locale_env() -> dict:
    """Копия ``os.environ`` с локалью, принудительно выставленной в ``C``.

    Pi наследует ``LC_ALL=ru_RU.UTF-8``/``LANG=ru_RU.UTF-8``; из-за этого ``pactl``
    печатает ЛОКАЛИЗОВАННЫЕ ключи (``Поток данных #16`` вместо ``Sink Input #16``)
    и ломает англо-ключевые парсеры. Значение ПРИСВАИВАЕМ (не ``setdefault``):
    переменные уже есть в окружении — ``setdefault`` не помогал. См. тот же
    приём в ``init._default_run``.
    """
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def parse_sink_input_by_pid(text: str, pid: int) -> Optional[int]:
    """Id sink-input процесса ``pid`` из ``pactl list sink-inputs``; иначе ``None``."""
    current = None
    pattern = re.compile(r'application\.process\.id\s*=\s*"?%d"?\s*$' % int(pid))
    for raw in str(text or "").splitlines():
        line = raw.strip()
        match = re.match(r"Sink Input #(\d+)", line)
        if match:
            current = int(match.group(1))
            continue
        if current is not None and pattern.search(line):
            return current
    return None
