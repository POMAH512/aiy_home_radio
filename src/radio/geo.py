"""Геоданные: публичный IP → город и координаты (без API-ключей).

Логика живёт в процессе радио (отдельного скрипта ``geoaddr`` больше нет):
``radio-web`` в фоне обновляет кэш ``geo.json``, ``radio-init`` перед
приветствием сверяет публичный IP с сохранённым и при смене IP обновляет кэш.

Точность принципиально ограничена IP-геолокацией: ±1 км (район/город).

Контракт ``geo.json`` (пишет только :func:`refresh_geo`):

.. code-block:: json

    {"ok": true, "version": "2.0", "timestamp": "2026-10-22T13:04:00",
     "public_ip": "1.2.3.4", "city": "Пенза",
     "coordinates": {"lat": 53.19, "lon": 45.01},
     "latitude": 53.19, "longitude": 45.01,
     "accuracy_m": 1100.0, "spread_m": 0.0,
     "providers": [{"name": "ipwho.is", "ok": true, "city": "Пенза"}],
     "warnings": []}

Приоритет координат для погоды: ``geo.json`` → ``weather.latitude/longitude``.

Модуль - ещё и CLI: ``python -m radio.geo [--out FILE] [--json] [--ip]``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import socket
import ssl
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .config import GeoConfig

log = logging.getLogger(__name__)

#: Версия формата ``geo.json``.
VERSION = "2.0"
#: User-Agent: Nominatim требует свой, остальные - просто вежливый.
USER_AGENT = "radio-geo/2.0 (Raspberry Pi; keyless geolocation)"
#: Формат ``timestamp`` в ``geo.json`` (локальное время).
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"
#: Радиус кластеризации точек провайдеров, м.
CLUSTER_RADIUS_M = 400.0
#: Сколько источников публичного IP спрашивать максимум.
_IP_SOURCES_NEEDED = 2

#: Источники публичного IP (первый - основной).
IP_SOURCES = [
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
    "https://ident.me",
]

#: Три независимых бэкенда. ip-api.com отдаёт город по-русски (``lang=ru``)
#: и поэтому предпочтителен для названия; ipwho.is - первый по надёжности.
IPINFO_URL = "https://ipinfo.io/{ip}json"
IPWHO_URL = "https://ipwho.is/{ip}"
IPAPI_URL = (
    "http://ip-api.com/json/{ip}"
    "?fields=status,message,country,countryCode,regionName,city,zip,lat,lon,"
    "timezone,isp,org,as,query&lang=ru"
)
#: Кто отдаёт город prefer-но: 0 - лучше всех (русское имя), 9 - нейтрально.
CITY_PRIORITY = {"ip-api.com": 0, "ipwho.is": 1, "ipinfo.io": 2}
#: Насколько точка провайдера может расходиться с центром кластера, чтобы его
#: название города считалось тем же городом (м). Провайдеры дают свои центры с
#: разбросом ~1 км, это нормально для IP-геолокации.
CITY_PICK_RADIUS_M = 2000.0


# --- HTTP -----------------------------------------------------------------


_IPV4_PATCHED = False
_OPENERS: Dict[bool, Any] = {}
_OPENERS_LOCK = threading.Lock()


def prefer_ipv4() -> None:
    """На Pi нет IPv6-маршрута: заставляем getaddrinfo отдавать IPv4.

    Без этого запросы падают с ``Network is unreachable``. Патч глобальный,
    поэтому ставится один раз (идемпотентно).
    """
    global _IPV4_PATCHED
    if _IPV4_PATCHED:
        return
    _IPV4_PATCHED = True
    original = socket.getaddrinfo

    def wrapper(host, port, family=0, type=0, proto=0, flags=0):
        if family in (0, socket.AF_UNSPEC):
            try:
                found = original(host, port, socket.AF_INET, type, proto, flags)
            except socket.gaierror:
                found = None
            if found:
                return found
        return original(host, port, family, type, proto, flags)

    socket.getaddrinfo = wrapper


def _opener(insecure: bool):
    """Opener без проверки сертификата - только как второй шанс (старый CA)."""
    with _OPENERS_LOCK:
        if insecure not in _OPENERS:
            handlers = []
            if insecure:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                handlers.append(urllib.request.HTTPSHandler(context=ctx))
            _OPENERS[insecure] = urllib.request.build_opener(*handlers)
        return _OPENERS[insecure]


def _transient(err: BaseException) -> bool:
    """Похоже ли на временный сбой (DNS/сеть), а не на «ответ не тот»."""
    msg = repr(err).lower()
    for token in (
        "name resolution",
        "temporary failure",
        "timed out",
        "connection reset",
        "network is unreachable",
        "connection refused",
        "remote end closed",
        "connection aborted",
    ):
        if token in msg:
            return True
    return False


def _brief(err: Any, limit: int = 160) -> str:
    """Короткий текст ошибки для журнала/JSON."""
    text = str(err).replace("\n", " ").strip()
    return text[:limit] if len(text) > limit else text


def http_get(
    url: str,
    timeout: float,
    want_json: bool = True,
    retries: int = 1,
) -> Tuple[Any, Optional[BaseException]]:
    """GET с таймаутом. Возвращает ``(data, None)`` или ``(None, error)``.

    ``retries`` - только для временных сбоев (DNS, обрыв). Сертификат
    проверяется; при ошибке сертификата пробуем второй opener без проверки
    (на Pi со старым CA это бывает).
    """
    prefer_ipv4()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru,en;q=0.7",
    }
    last_err: Optional[BaseException] = None
    for attempt in range(retries + 1):
        for insecure in (False, True):
            try:
                request = urllib.request.Request(url, headers=headers)
                with _opener(insecure).open(request, timeout=timeout) as resp:
                    raw = resp.read()
                text = raw.decode("utf-8", "replace").strip()
                if want_json:
                    return json.loads(text), None
                return text, None
            except Exception as exc:  # noqa: BLE001 - любой сбой = нет данных
                last_err = exc
                msg = repr(exc).lower()
                cert_problem = "certificate" in msg or isinstance(exc, ssl.SSLError)
                if insecure or not cert_problem:
                    break
        if attempt < retries and last_err is not None and _transient(last_err):
            time.sleep(0.6 + 0.4 * attempt)
            continue
        break
    return None, last_err


# --- общие парсеры --------------------------------------------------------


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _num(value: Any, limit: Optional[float] = None) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    if limit is not None and abs(number) > limit:
        return None
    return number


def _pick(data: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = _clean(data.get(key))
        if value:
            return value
    return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между точками, м."""
    radius = 6371008.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _valid_ip(text: Optional[str]) -> bool:
    if not text:
        return False
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, text)
            return True
        except OSError:
            pass
    return False


# --- публичный IP ---------------------------------------------------------


def detect_public_ip(timeout: float = 5.0) -> Optional[str]:
    """Текущий публичный IP или ``None`` (сеть недоступна).

    Спрашиваем до двух источников: так видно расхождение (провайдер отдаёт
    разные IP), но не тратим время на все четыре.
    """
    found: List[str] = []
    for url in IP_SOURCES:
        text, err = http_get(url, timeout, want_json=False)
        if text:
            candidate = text.split()[0].strip()
            if _valid_ip(candidate):
                found.append(candidate)
                if len(found) >= _IP_SOURCES_NEEDED:
                    break
        elif err is not None:
            log.debug("geo: %s не ответил: %s", url, _brief(err))
    if not found:
        log.warning("geo: публичный IP не определён (нет сети?)")
        return None
    unique = sorted(set(found))
    if len(unique) > 1:
        log.warning("geo: источники дали разные IP: %s", ", ".join(unique))
    return unique[0]


# --- провайдеры IP-геолокации --------------------------------------------


def parse_ipwhois(data: Dict[str, Any]) -> Dict[str, Any]:
    """ipwho.is: ``latitude``/``longitude`` и ``city`` в корне."""
    if data.get("success") is False:
        raise ValueError(data.get("message") or "success=false")
    connection = data.get("connection") or {}
    return {
        "ip": _clean(data.get("ip")),
        "city": _clean(data.get("city")),
        "region": _clean(data.get("region")),
        "country": _clean(data.get("country")),
        "country_code": _clean(data.get("country_code")),
        "lat": _num(data.get("latitude"), 90),
        "lon": _num(data.get("longitude"), 180),
        "isp": _clean(connection.get("isp")),
        "org": _clean(connection.get("org")),
    }


def parse_ipapi(data: Dict[str, Any]) -> Dict[str, Any]:
    """ip-api.com: ``status`` + ``lat``/``lon`` + ``query`` (IP)."""
    if data.get("status") != "success":
        raise ValueError(data.get("message") or ("status=%s" % data.get("status")))
    return {
        "ip": _clean(data.get("query")),
        "city": _clean(data.get("city")),
        "region": _clean(data.get("regionName")),
        "country": _clean(data.get("country")),
        "country_code": _clean(data.get("countryCode")),
        "lat": _num(data.get("lat"), 90),
        "lon": _num(data.get("lon"), 180),
        "isp": _clean(data.get("isp")),
        "org": _clean(data.get("org")),
    }


def parse_ipinfo(data: Dict[str, Any]) -> Dict[str, Any]:
    """ipinfo.io: координаты строкой ``loc`` = ``"lat,lon"``."""
    lat = lon = None
    loc = _clean(data.get("loc"))
    if loc and "," in loc:
        first, second = loc.split(",", 1)
        lat, lon = _num(first, 90), _num(second, 180)
    return {
        "ip": _clean(data.get("ip")),
        "city": _clean(data.get("city")),
        "region": _clean(data.get("region")),
        "country": _clean(data.get("country")),
        "lat": lat,
        "lon": lon,
        "org": _clean(data.get("org")),
    }


#: Три независимых бэкенда (ipwho.is и ipwhois.app ранее делили один - убран).
PROVIDERS: List[Dict[str, Any]] = [
    {
        "name": "ipwho.is",
        "weight": 1.0,
        "parse": parse_ipwhois,
        "url": lambda ip: IPWHO_URL.format(ip=ip or ""),
    },
    {
        "name": "ip-api.com",
        "weight": 1.0,
        "parse": parse_ipapi,
        "url": lambda ip: IPAPI_URL.format(ip=ip or ""),
    },
    {
        "name": "ipinfo.io",
        "weight": 0.8,
        "parse": parse_ipinfo,
        "url": lambda ip: IPINFO_URL.format(ip=(ip + "/") if ip else ""),
    },
]

#: Поля, которые переносим из разобранного ответа в запись провайдера.
_PROVIDER_FIELDS = (
    "ip",
    "city",
    "region",
    "country",
    "country_code",
    "lat",
    "lon",
    "isp",
    "org",
)


def query_providers(ip: Optional[str], timeout: float) -> List[Dict[str, Any]]:
    """Спрашивает всех провайдеров параллельно; падение любого не ломает."""

    def job(spec: Dict[str, Any]) -> Dict[str, Any]:
        url = spec["url"](ip)
        record: Dict[str, Any] = {
            "name": spec["name"],
            "weight": spec["weight"],
            "ok": False,
            "error": None,
        }
        data, err = http_get(url, timeout)
        if err is not None:
            record["error"] = _brief(err)
            return record
        try:
            fields = spec["parse"](data if isinstance(data, dict) else {})
        except Exception as exc:  # noqa: BLE001 - один провайдер не критичен
            record["error"] = _brief(exc)
            return record
        for key in _PROVIDER_FIELDS:
            record[key] = fields.get(key)
        record["ok"] = record.get("lat") is not None and record.get("lon") is not None
        if not record["ok"] and not record["error"]:
            record["error"] = "нет координат в ответе"
        return record

    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        return list(pool.map(job, PROVIDERS))


def build_clusters(providers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Кластеризует точки провайдеров (радиус ``CLUSTER_RADIUS_M``).

    Вес кластера - сумма весов провайдеров, попавших в него; центр -
    среднее по точкам. Первый кластер - самый «тяжёлый».
    """
    points = [item for item in providers if item.get("ok")]
    clusters: List[Dict[str, Any]] = []
    for point in points:
        placed = False
        for cluster in clusters:
            distance = haversine_m(
                cluster["lat"], cluster["lon"], point["lat"], point["lon"]
            )
            if distance <= CLUSTER_RADIUS_M:
                count = cluster["count"] + 1
                cluster["lat"] = (cluster["lat"] * cluster["count"] + point["lat"]) / count
                cluster["lon"] = (cluster["lon"] * cluster["count"] + point["lon"]) / count
                cluster["count"] = count
                cluster["weight"] += point.get("weight", 1.0)
                cluster["members"].append(point["name"])
                placed = True
                break
        if placed:
            continue
        clusters.append(
            {
                "lat": point["lat"],
                "lon": point["lon"],
                "count": 1,
                "weight": point.get("weight", 1.0),
                "members": [point["name"]],
            }
        )
    clusters.sort(key=lambda item: (item["weight"], item["count"]), reverse=True)
    return clusters


def accuracy_stats(
    clusters: List[Dict[str, Any]], primary: Dict[str, Any]
) -> Tuple[float, float]:
    """Радиус, покрывающий 75 % веса, и полный разброс, м."""
    items = [
        (
            haversine_m(primary["lat"], primary["lon"], cluster["lat"], cluster["lon"]),
            cluster["weight"],
        )
        for cluster in clusters
    ]
    total = sum(weight for _, weight in items) or 1.0
    items.sort()
    accuracy = 0.0
    covered = 0.0
    for distance, weight in items:
        accuracy = distance
        covered += weight
        if covered / total >= 0.75:
            break
    spread = max((distance for distance, _ in items), default=0.0)
    return accuracy, spread


def resolve_city(
    providers: List[Dict[str, Any]], primary: Dict[str, Any]
) -> Optional[str]:
    """Город - у провайдера, чья точка ближе к центру кластера.

    При равном расстоянии выигрывает ``CITY_PRIORITY`` (ip-api.com отдаёт
    русское название - его и произносит приветствие).
    """
    candidates = [item for item in providers if item.get("ok") and item.get("city")]
    if not candidates:
        return None

    def distance(item: Dict[str, Any]) -> float:
        return haversine_m(
            primary["lat"], primary["lon"], item["lat"], item["lon"]
        )

    near = [item for item in candidates if distance(item) <= CITY_PICK_RADIUS_M]
    pool = near or candidates
    pool.sort(key=lambda item: (CITY_PRIORITY.get(item["name"], 9), distance(item)))
    return _clean(pool[0]["city"])


# --- чтение/запись кэша ---------------------------------------------------


@dataclass(frozen=True)
class GeoInfo:
    """Геоданные из кэша; любое поле может отсутствовать."""

    city: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    accuracy_m: Optional[float] = None
    #: Возраст данных, сек (по ``timestamp`` или mtime файла).
    age_s: Optional[float] = None
    #: Публичный IP, для которого посчитаны координаты.
    public_ip: Optional[str] = None

    @property
    def has_coordinates(self) -> bool:
        return self.lat is not None and self.lon is not None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_text(value: Any) -> Optional[str]:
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
    """Читает ``geo.json``; ``None`` - файла нет или он не объект.

    Битые поля не ломают чтение: получается ``GeoInfo`` без координат.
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
        public_ip=_as_text(data.get("public_ip")),
    )


def read_city(path: Union[str, Path]) -> Optional[str]:
    """Город из ``geo.json`` (``None`` - нет файла/города)."""
    info = read_geo(path)
    return info.city if info is not None else None


def write_geo(path: Union[str, Path], payload: Dict[str, Any]) -> None:
    """Атомарная запись JSON: читатель никогда не увидит половину файла."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, target)


# --- обновление кэша ------------------------------------------------------


def _build_payload(
    public_ip: Optional[str],
    providers: List[Dict[str, Any]],
    clusters: List[Dict[str, Any]],
    accuracy: float,
    spread: float,
    city: Optional[str],
    warnings: List[str],
) -> Dict[str, Any]:
    primary = clusters[0]
    lat = round(float(primary["lat"]), 6)
    lon = round(float(primary["lon"]), 6)
    return {
        "ok": True,
        "version": VERSION,
        "timestamp": time.strftime(_TIMESTAMP_FORMAT),
        "public_ip": public_ip,
        "city": city,
        "coordinates": {"lat": lat, "lon": lon},
        "latitude": lat,
        "longitude": lon,
        "accuracy_m": round(accuracy, 1),
        "spread_m": round(spread, 1),
        "providers": [
            {
                "name": item.get("name"),
                "ok": bool(item.get("ok")),
                "city": item.get("city"),
                "error": item.get("error"),
            }
            for item in providers
        ],
        "warnings": warnings,
    }


def refresh_geo(
    cfg: Any,
    *,
    timeout: Optional[float] = None,
    public_ip: Optional[str] = None,
) -> Optional[GeoInfo]:
    """Определяет город/координаты по IP и перезаписывает ``geo.json``.

    :param timeout: таймаут одного HTTP-запроса (по умолчанию ``geo.timeout``);
        приветствие передаёт сюда урезанное значение, чтобы не тормозить загрузку.
    :param public_ip: уже определённый IP (чтобы не спрашивать дважды).
    :returns: прочитанный кэш или ``None`` (нет координат / geo выключен).
    """
    geo_cfg = getattr(cfg, "geo", None)
    if geo_cfg is None or not getattr(geo_cfg, "enabled", True):
        return None
    request_timeout = float(timeout if timeout is not None else geo_cfg.timeout)
    address = public_ip or detect_public_ip(request_timeout)
    providers = query_providers(address, request_timeout)
    clusters = build_clusters(providers)
    if not clusters:
        log.warning(
            "geo: ни один провайдер не дал координат (%s)",
            ", ".join(
                "%s: %s" % (item["name"], item.get("error") or "нет данных")
                for item in providers
            ),
        )
        return None

    accuracy, spread = accuracy_stats(clusters, clusters[0])
    city = resolve_city(providers, clusters[0])
    warnings: List[str] = []
    if not address:
        warnings.append("публичный IP не определён")
    if not city:
        warnings.append("город не определён ни одним провайдером")
    if spread > 1500:
        warnings.append(
            "источники расходятся на %.1f км - город определён грубо" % (spread / 1000.0)
        )

    payload = _build_payload(
        address, providers, clusters, accuracy, spread, city, warnings
    )
    write_geo(geo_cfg.out_file, payload)
    log.info(
        "geo: координаты обновлены: %s, %s (%s, ±%.0f м)",
        payload["latitude"],
        payload["longitude"],
        city or "город не определён",
        accuracy,
    )
    return read_geo(geo_cfg.out_file)


def active_geo(cfg: Any) -> Optional[GeoInfo]:
    """Кэш ``geo.json``, если гео включено; иначе ``None``."""
    geo_cfg = getattr(cfg, "geo", None)
    if geo_cfg is None or not getattr(geo_cfg, "enabled", True):
        return None
    return read_geo(geo_cfg.out_file)


def resolve_coordinates(cfg: Any) -> Optional[Tuple[float, float]]:
    """Координаты для погоды: ``geo.json``, затем конфиг; иначе ``None``."""
    info = active_geo(cfg)
    if info is not None and info.lat is not None and info.lon is not None:
        log.debug("geo: координаты из geo.json: %s, %s", info.lat, info.lon)
        return (info.lat, info.lon)

    weather_cfg = getattr(cfg, "weather", None)
    if (
        weather_cfg is not None
        and weather_cfg.latitude is not None
        and weather_cfg.longitude is not None
    ):
        log.debug("geo: координаты из конфига (geo.json недоступен)")
        return (weather_cfg.latitude, weather_cfg.longitude)
    return None


def city_for_greeting(
    cfg: Any,
    *,
    ip_timeout: float = 3.0,
    refresh_timeout: Optional[float] = None,
) -> Optional[str]:
    """Город для приветствия: кэш, а при смене публичного IP - свежий.

    Логика (решение 22.10.2026): возраст сам по себе ничего не значит -
    устройство может стоять выключенным ночь в том же городе. Признак
    переезда - смена публичного IP.

    1. Нет кэша - ``None`` (приветствие без города).
    2. IP не определился (нет сети) или совпал с кэшем - город из кэша,
       мгновенно.
    3. IP изменился - обновляем кэш (``refresh_geo`` с урезанным таймаутом)
       и говорим новый город; не вышло - ``None`` (не врём).
    """
    geo_cfg = getattr(cfg, "geo", None)
    if geo_cfg is None or not getattr(geo_cfg, "enabled", True):
        return None
    cached = read_geo(geo_cfg.out_file)
    if cached is None:
        return None

    current_ip = detect_public_ip(ip_timeout)
    if not current_ip or not cached.public_ip or current_ip == cached.public_ip:
        return cached.city

    log.info(
        "geo: публичный IP сменился (%s → %s), обновляю город для приветствия",
        cached.public_ip,
        current_ip,
    )
    budget = float(
        refresh_timeout
        if refresh_timeout is not None
        else getattr(geo_cfg, "greeting_refresh_timeout", 25.0)
    )
    per_request = max(1.0, min(float(geo_cfg.timeout), budget / 4.0))
    fresh = refresh_geo(cfg, timeout=per_request, public_ip=current_ip)
    if fresh is not None and fresh.city:
        return fresh.city
    log.warning("geo: город после смены IP не определён - приветствие без города")
    return None


class GeoRefresher:
    """Фоновое обновление ``geo.json`` в ``radio-web``.

    Одна попытка при старте; если не вышло - повтор каждые
    ``geo.retry_seconds`` до первого успеха. После успеха поток выходит:
    смена IP ловится при следующей загрузке (``city_for_greeting``).
    """

    def __init__(
        self,
        cfg: Any,
        refresh: Callable[..., Optional[GeoInfo]] = refresh_geo,
    ) -> None:
        self._cfg = cfg
        self._refresh = refresh
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Запускает поток, если гео включено (идемпотентно)."""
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
        retry = max(0.0, float(getattr(self._cfg.geo, "retry_seconds", 60.0)))
        while not self._stop.is_set():
            info = self._refresh(self._cfg)
            if info is not None and info.has_coordinates:
                return
            log.warning("geo: координаты не обновлены, повтор через %.0f с", retry)
            if self._stop.wait(retry):
                return


# --- CLI ------------------------------------------------------------------


def _parse_args(argv: Optional[List[str]] = None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m radio.geo",
        description="Город и координаты по публичному IP (без API-ключей).",
    )
    parser.add_argument("--out", default=None, metavar="ФАЙЛ",
                        help="куда писать JSON (по умолчанию /home/pi/geo.json)")
    parser.add_argument("--json", action="store_true", help="вывод в JSON")
    parser.add_argument("--ip", action="store_true",
                        help="только публичный IP (быстрый режим)")
    parser.add_argument("--timeout", type=float, default=12.0,
                        help="таймаут одного запроса, сек (по умолчанию 12)")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI: 0 - успех, 2 - геоданные не получены, 130 - Ctrl-C."""
    args = _parse_args(argv)
    timeout = max(1.0, float(args.timeout))

    if args.ip:
        address = detect_public_ip(timeout)
        if not address:
            return 2
        print(address)
        return 0

    cfg = GeoConfig(
        enabled=True,
        out_file=Path(args.out or "/home/pi/geo.json"),
        timeout=timeout,
    )

    class _Cfg:
        geo = cfg

    info = refresh_geo(_Cfg(), timeout=timeout)
    if info is None or not info.has_coordinates:
        return 2
    payload = read_geo(cfg.out_file)
    data = {
        "city": info.city,
        "coordinates": {"lat": info.lat, "lon": info.lon},
        "accuracy_m": info.accuracy_m,
        "public_ip": info.public_ip,
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print("Город: %s" % (payload.city if payload and payload.city else "не определён"))
        print("Координаты: %s, %s" % (info.lat, info.lon))
        if info.accuracy_m is not None:
            print("Точность: ±%.1f км" % (info.accuracy_m / 1000.0))
        if info.public_ip:
            print("IP: %s" % info.public_ip)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
