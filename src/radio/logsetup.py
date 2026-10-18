"""Единая настройка логирования: ротация в файл + дублирование в stderr.

Модуль идемпотентен: повторный :func:`setup_logging` с тем же именем НЕ добавляет
второй набор обработчиков (иначе строки дублировались бы при повторных вызовах из
разных точек входа).

Файл: ``cfg.paths.log_dir / f"{name}.log"`` (UTF-8, ~256 КБ × 3 файла).
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Set

#: Формат строки лога (единый для файла и stderr).
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

#: Размер файла до ротации, байт.
_MAX_BYTES = 256 * 1024

#: Сколько резервных файлов хранить.
_BACKUP_COUNT = 2

#: Имена, для которых логирование уже настроено (защита от дублей).
_configured: Set[str] = set()


def setup_logging(cfg: Any, name: str) -> None:
    """Настраивает корневой логгер на INFO: ``<log_dir>/<name>.log`` + stderr.

    Best-effort: при невозможности открыть файл остаётся только stderr. Никогда
    не поднимает исключений.
    """
    if name in _configured:
        return
    _configured.add(name)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(_FORMAT)

    try:
        log_dir = Path(cfg.paths.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / f"{name}.log",
            maxBytes=_MAX_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except Exception:  # noqa: BLE001 - лог не критичен для работы
        pass

    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(formatter)
    root.addHandler(stream)
