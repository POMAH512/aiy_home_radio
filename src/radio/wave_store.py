"""Волна и флаг «грузится волна» поверх обычного ``dict``.

Точный порт логики rpi-radio: helpers не трогают диск и локи, а лишь читают и
меняют переданный словарь (``sig``/``titles``/``cursor``/``stall_since``/
``pending``/``until``). Дисковое хранилище — тонкая обёртка (см. ``radio.wave``).
"""

from __future__ import annotations

import time
from typing import List, Optional, Tuple


def wave_read(data: dict) -> Tuple[str, List[str], int, Optional[float]]:
    """Прочитать волну: ``(sig, titles, cursor, stall_since)``."""
    titles = [str(t) for t in (data.get("titles") or []) if str(t).strip()]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    cursor = max(0, min(cursor, len(titles)))
    raw = data.get("stall_since")
    try:
        stall: Optional[float] = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        stall = None
    return str(data.get("sig") or ""), titles, cursor, stall


def wave_set(data: dict, sig: str, titles: List[str]) -> bool:
    """Зафиксировать манифест волны. ``True`` — это новая волна (``sig`` изменился).

    Пустой ``titles`` игнорируем (манифест мог быть временно удалён другим
    клиентом) — текущую волну не стираем. При новой волне курсор и ``stall``
    сбрасываются.
    """
    titles = [str(t) for t in titles if str(t).strip()]
    if not titles:
        return False
    if str(data.get("sig") or "") == sig:
        return False
    data["sig"] = sig
    data["titles"] = titles
    data["cursor"] = 0
    data.pop("stall_since", None)
    return True


def wave_advance(data: dict, n: int = 1) -> None:
    """Сдвинуть курсор волны на ``n`` пунктов (пункт забран или пропущен)."""
    titles = [str(t) for t in (data.get("titles") or [])]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    data["cursor"] = max(0, min(len(titles), cursor + max(0, int(n))))
    data.pop("stall_since", None)


def wave_stall(data: dict, ts: Optional[float]) -> None:
    """Запомнить/сбросить момент «упёрлись в недоступный пункт волны»."""
    if ts is None:
        data.pop("stall_since", None)
    else:
        data["stall_since"] = float(ts)


def available_set(data: dict, names: List[str]) -> None:
    """Запомнить имена серверных аудиофайлов, виденных в последнем такте."""
    data["available"] = [str(n) for n in names if str(n).strip()]


def available_get(data: dict) -> List[str]:
    """Имена серверных аудиофайлов из последнего такта (может быть пусто)."""
    return [str(n) for n in (data.get("available") or []) if str(n).strip()]


def pending_set(data: dict, pending: bool, ttl: Optional[float] = None) -> None:
    """Выставить/снять флаг «грузится волна» (``ttl`` — авто-снятие, сек)."""
    data["pending"] = bool(pending)
    if pending and ttl:
        data["until"] = time.time() + float(ttl)
    else:
        data.pop("until", None)


def pending_get(data: dict) -> bool:
    """Идёт ли загрузка новой волны (с учётом TTL)."""
    if not data.get("pending"):
        return False
    until = data.get("until")
    if until is not None:
        try:
            if time.time() >= float(until):
                return False
        except (TypeError, ValueError):
            return False
    return True
