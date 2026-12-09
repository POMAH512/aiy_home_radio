"""Состояние волны «Моего плейлиста» в ``data/wave_state.json``.

Тонкая дисков ая обёртка над :mod:`radio.wave_store` (порт ``legacy.wavestate``
из rpi-radio): один файл, простой замок, атомарная запись ``tmp`` + ``os.replace``.

В файле живут два независимых блока:

- **волна** - ``sig``/``titles``/``cursor``/``stall_since``: подпись манифеста
  сервера, его пункты, сколько уже забрано и когда мы «застряли» на недоступном
  пункте. Смена ``sig`` (новый манифест) сбрасывает курсор и stall;
- **флаг «грузится волна»** - ``pending``/``until``: для спиннера «Загружаю
  волну…». Ставится при отправке ``request.txt`` и снимается, когда волна пришла
  либо истёк TTL (``until``).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import List, Optional, Tuple

from . import wave_store

log = logging.getLogger(__name__)


class WaveState:
    """Волна и флаг загрузки в одном JSON-файле под замком."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    # --- диск ------------------------------------------------------------

    def _load(self) -> dict:
        """Читает JSON; при ошибке/отсутствии - пустой словарь."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        """Атомарно пишет JSON (tmp + ``os.replace``)."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(str(self.path) + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            log.debug("wave_state: не удалось сохранить состояние", exc_info=True)

    # --- волна -----------------------------------------------------------

    def read(self) -> Tuple[str, List[str], int, Optional[float]]:
        """Прочитать волну: ``(sig, titles, cursor, stall_since)``."""
        with self._lock:
            return wave_store.wave_read(self._load())

    def set_wave(self, sig: str, titles: List[str]) -> bool:
        """Зафиксировать манифест; ``True`` - это новая волна (курсор сброшен)."""
        with self._lock:
            data = self._load()
            changed = wave_store.wave_set(data, sig, titles)
            if changed:
                self._save(data)
            return changed

    def advance(self, n: int = 1) -> None:
        """Сдвинуть курсор волны на ``n`` пунктов."""
        with self._lock:
            data = self._load()
            wave_store.wave_advance(data, n)
            self._save(data)

    def set_explicit_query(self, query: str) -> None:
        """Запомнить текст ЯВНОГО заказа (веб-форма/отложенный заказ).

        Нужен, чтобы первый пункт ответной волны (сама заказанная песня) не
        отбрасывался антиповтором: явный заказ - воля пользователя. Пустая
        строка очищает пометку.
        """
        with self._lock:
            data = self._load()
            text = str(query or "").strip()
            if text:
                data["explicit_query"] = text
            else:
                data.pop("explicit_query", None)
            self._save(data)

    def explicit_query(self) -> str:
        """Текст последнего явного заказа (``""`` - не было/уже отработан)."""
        with self._lock:
            return str(self._load().get("explicit_query") or "")

    def remaining(self) -> List[str]:
        """Названия волны, которые ещё не забраны (хвост для UI)."""
        _sig, titles, cursor, _stall = self.read()
        return titles[cursor:]

    def set_stall(self, ts: Optional[float]) -> None:
        """Запомнить/сбросить момент «упёрлись в недоступный пункт волны»."""
        with self._lock:
            data = self._load()
            wave_store.wave_stall(data, ts)
            self._save(data)

    def set_available(self, names: List[str]) -> None:
        """Запомнить серверные аудиофайлы последнего такта (для хвоста UI).

        Пишем только если список изменился, чтобы не дёргать диск каждый такт.
        """
        with self._lock:
            data = self._load()
            if wave_store.available_get(data) == [str(n) for n in names if str(n).strip()]:
                return
            wave_store.available_set(data, names)
            self._save(data)

    def available(self) -> List[str]:
        """Серверные аудиофайлы из последнего такта (пусто, если данных нет)."""
        with self._lock:
            return wave_store.available_get(self._load())

    # --- флаг «грузится волна» -------------------------------------------

    def set_pending(self, pending: bool, ttl: Optional[float] = None) -> None:
        """Выставить/снять флаг загрузки (``ttl`` - авто-снятие, сек)."""
        with self._lock:
            data = self._load()
            wave_store.pending_set(data, pending, ttl)
            self._save(data)

    def is_pending(self) -> bool:
        """Идёт ли загрузка волны (с учётом TTL)."""
        with self._lock:
            return wave_store.pending_get(self._load())
