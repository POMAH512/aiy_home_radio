"""Геоданные устройства: город и координаты из ``geo.json`` (geoaddr).

``geoaddr`` определяет местоположение по публичному IP без API-ключей и пишет
JSON-файл атомарно (по умолчанию ``/home/pi/geo.json``). Радио само в сеть за
геоданными не ходит: оно читает готовый файл, а обновляет его фоновый поток
``radio-web`` (:class:`GeoRefresher`).

Модуль терпим к данным: отсутствие файла, битый JSON или неполные поля — это
``None``/пустые атрибуты, а не исключение. Приоритет координат для погоды:
``geo.json`` → ``weather.latitude/longitude`` из конфига.
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Tuple, Union

from .config import Config

log = logging.getLogger(__name__)

#: Формат ``timestamp`` в geo.json (локальное время устройства).
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"

Command = Union[str, Sequence[str]]


@dataclass(frozen=True)
class GeoInfo:
    """Прочитанные геоданные; любое поле может отсутствовать."""

    city: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    accuracy_m: Optional[float] = None
    #: Возраст данных, сек (по ``timestamp`` или времени изменения файла).
    age_s: Optional[float] = None
    address: Optional[str] = None

    @property
    def has_coordinates(self) -> bool:
        """Заданы ли обе координаты."""
        return self.lat is not None and self.lon is not None


def _as_float(value: Any) -> Optional[float]:
    """Приводит значение к float; мусор и bool -> ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_text(value: Any) -> Optional[str]:
    """Непустая строка без пробелов по краям или ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _age_seconds(path: Path, timestamp: Any) -> Optional[float]:
    """Возраст данных: по ``timestamp`` geo.json, иначе по mtime файла."""
    now = time.time()
    if isinstance(timestamp, str) and timestamp.strip():
        try:
            parsed = datetime.strptime(timestamp.strip(), _TIMESTAMP_FORMAT)
        except ValueError:
            parsed = None
        if parsed is not None:
            return max(0.0, now - parsed.timestamp())
    try:
        return max(0.0, now - path.stat().st_mtime)
    except OSError:
        return None


def read_geo(path: Union[str, Path]) -> Optional[GeoInfo]:
    """Читает ``geo.json``.

    :returns: данные файла; ``None`` — файла нет, JSON битый или это не объект.
        Валидный JSON без координат даёт :class:`GeoInfo` без координат
        (``has_coordinates`` = ``False``): город может быть известен отдельно.
    """
    file_path = Path(path)
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("geo: файл %s не прочитан: %s", file_path, exc)
        return None
    if not isinstance(data, dict):
        log.debug("geo: файл %s содержит не объект", file_path)
        return None

    coordinates = data.get("coordinates")
    if not isinstance(coordinates, dict):
        coordinates = {}
    lat = _as_float(coordinates.get("lat"))
    if lat is None:
        lat = _as_float(data.get("latitude"))
    lon = _as_float(coordinates.get("lon"))
    if lon is None:
        lon = _as_float(data.get("longitude"))

    return GeoInfo(
        city=_as_text(data.get("city")),
        lat=lat,
        lon=lon,
        accuracy_m=_as_float(data.get("accuracy_m")),
        age_s=_age_seconds(file_path, data.get("timestamp")),
        address=_as_text(data.get("address")),
    )


def read_city(path: Union[str, Path]) -> Optional[str]:
    """Город из ``geo.json`` или ``None`` (для приветствия)."""
    info = read_geo(path)
    return info.city if info is not None else None


def _command_args(command: Command) -> list:
    """Разбирает команду в список аргументов (строка — через ``shlex``)."""
    if isinstance(command, str):
        text = command.strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError as exc:
            log.warning("geo: не удалось разобрать команду %r: %s", command, exc)
            return []
    return [str(item) for item in command]


def ensure_geo(
    command: Command,
    out_file: Union[str, Path],
    timeout: float = 60.0,
) -> Optional[GeoInfo]:
    """Запускает geoaddr и читает результат.

    Команда вызывается как ``<command> --out <out_file>``. Возвращает данные
    файла или ``None``: ненулевой код возврата (``2`` — геоданные не получены),
    таймаут, ошибка запуска, файл не прочитан.
    """
    args = _command_args(command)
    if not args:
        return None
    out_path = Path(out_file)
    argv = [*args, "--out", str(out_path)]
    log.info("geo: запрашиваю координаты: %s", " ".join(argv))
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout)),
        )
    except subprocess.TimeoutExpired:
        log.warning("geo: команда не завершилась за %.0f с", timeout)
        return None
    except OSError as exc:
        log.warning("geo: не удалось запустить %r: %s", args[0], exc)
        return None

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        log.warning(
            "geo: команда вернула код %s%s",
            result.returncode,
            (": " + stderr) if stderr else "",
        )
        return None
    return read_geo(out_path)


def active_geo(cfg: Config) -> Optional[GeoInfo]:
    """Данные из ``geo.json``, если источник включён; иначе ``None``."""
    geo_cfg = getattr(cfg, "geo", None)
    if geo_cfg is None or not getattr(geo_cfg, "enabled", True):
        return None
    return read_geo(geo_cfg.out_file)


def resolve_coordinates(cfg: Config) -> Optional[Tuple[float, float]]:
    """Координаты для погоды: ``geo.json``, затем конфиг; иначе ``None``."""
    info = active_geo(cfg)
    if info is not None:
        lat, lon = info.lat, info.lon
        if lat is not None and lon is not None:
            log.debug("geo: координаты из geo.json: %s, %s", lat, lon)
            return (lat, lon)

    weather_cfg = getattr(cfg, "weather", None)
    if (
        weather_cfg is not None
        and weather_cfg.latitude is not None
        and weather_cfg.longitude is not None
    ):
        log.debug("geo: координаты из конфига (geo.json недоступен)")
        return (weather_cfg.latitude, weather_cfg.longitude)
    return None


class GeoRefresher:
    """Фоновое обновление ``geo.json`` в radio-web.

    Одна попытка при старте сервиса; если она не удалась — повтор каждые
    ``geo.retry_seconds`` до первого успеха. После успеха поток завершается:
    до следующей загрузки данные не перезапрашиваются (как в согласованном
    плане «один запуск за загрузку»).
    """

    def __init__(
        self,
        cfg: Config,
        refresh: Callable[[Command, Union[str, Path], float], Optional[GeoInfo]] = ensure_geo,
    ) -> None:
        self._cfg = cfg
        self._refresh = refresh
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Запускает поток, если геоданные включены (идемпотентно)."""
        if not getattr(self._cfg.geo, "enabled", True):
            return
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="geo-refresh", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Останавливает поток (не дольше ``timeout``)."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, float(timeout)))

    def _run(self) -> None:
        geo_cfg = self._cfg.geo
        retry = max(0.0, float(getattr(geo_cfg, "retry_seconds", 60.0)))
        while not self._stop.is_set():
            info = self._refresh(geo_cfg.command, geo_cfg.out_file, geo_cfg.timeout)
            if info is not None and info.has_coordinates:
                log.info(
                    "geo: координаты получены: %s, %s (%s)",
                    info.lat,
                    info.lon,
                    info.city or "город не определён",
                )
                return
            log.warning("geo: координаты не получены, повтор через %.0f с", retry)
            if self._stop.wait(retry):
                return
