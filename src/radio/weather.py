"""Погода без API-ключа и rule-based подсказка по одежде.

Источники (в порядке попытки):

1. **MET Norway** (``api.met.no``, Locationforecast 2.0) - основной: отвечает
   за ~1 с и доступен из сетей, где Open-Meteo и wttr.in не работают;
2. **wttr.in** (JSON ``?format=j1``) - запасной, если MET недоступен.

Оба ответа нормализуются к форме Open-Meteo (``{"current": {...}}``), чтобы
остальной код не зависел от источника данных. MET требует осмысленный
``User-Agent`` с контактом - см. :data:`USER_AGENT`.

Сетевой запрос выполняется лениво; ``requests`` импортируется внутри функции,
поэтому модуль можно импортировать и тестировать без установленного requests.
Координаты берутся из ``geo.json``, затем из ``config.yaml``.

Если задан ``weather.proxy`` (на Pi 3 - ``http://127.0.0.1:12335``, локальный
Hiddify-прокси), сначала делается короткий прямой зонд MET: ответил 200 -
работаем без прокси (обычно так быстрее); не ответил - запросы идут через
прокси. Если погода так и не получена и задана ``weather.refresh_command`` -
в фоне запускается «прогрев» прокси (на Pi 3 - ``vpngw-refresh.service``).
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import time
from typing import Any, Dict, Optional, Tuple

from .config import Config, WeatherConfig
from .geo import resolve_coordinates

log = logging.getLogger(__name__)

MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
WTTR_URL = "https://wttr.in"
#: MET просит указывать контакт в User-Agent (условия использования API).
USER_AGENT = "aiy_home_radio/1.0 (github.com/POMAH512/aiy-radio)"

#: Предел одной попытки MET, сек (сервис быстрый; не ждём по 15 с).
_MET_TIMEOUT = 8.0
#: Предел попытки wttr.in, сек (с части сетей он отвечает десятками секунд).
_WTTR_TIMEOUT = 8.0
#: Сколько попыток делать к MET, прежде чем уйти на запасной источник.
_MET_ATTEMPTS = 2
#: Предел «быстрого зонда» напрямую (без прокси), сек. Прямой MET обычно
#: отвечает за ~0.2-0.3 с; если за это время не вышло - идём через прокси,
#: чтобы не терять секунды на заблокированном прямом пути.
_DIRECT_PROBE_TIMEOUT = 2.5
#: Не чаще одного автозапуска прогрева прокси в этот интервал, сек
#: (refresh идёт ~18-20 мин; отметка - ``data/.weather-refresh.last``).
_REFRESH_COOLDOWN = 1200.0

#: ``symbol_code`` MET (без суффикса времени суток) → ближайший WMO-код.
_MET_SYMBOL_TO_WMO = {
    "clearsky": 0,
    "fair": 1,
    "partlycloudy": 2,
    "cloudy": 3,
    "fog": 45,
    "lightfog": 45,
    "lightrain": 61,
    "rain": 63,
    "heavyrain": 65,
    "lightrainshowers": 80,
    "rainshowers": 81,
    "heavyrainshowers": 82,
    "lightsleet": 66,
    "sleet": 66,
    "heavysleet": 67,
    "lightsnow": 71,
    "snow": 73,
    "heavysnow": 75,
    "lightsnowshowers": 85,
    "snowshowers": 86,
    "rainandthunder": 95,
    "snowandthunder": 95,
    "sleetandthunder": 95,
}

#: Расшифровка WMO weather codes на русском.
WEATHER_CODES = {
    0: "ясно",
    1: "в основном ясно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "туман с изморозью",
    51: "морось слабая",
    53: "морось умеренная",
    55: "морось сильная",
    56: "ледяная морось",
    57: "ледяная морось сильная",
    61: "дождь слабый",
    63: "дождь умеренный",
    65: "дождь сильный",
    66: "ледяной дождь",
    67: "ледяной дождь сильный",
    71: "снег слабый",
    73: "снег умеренный",
    75: "снег сильный",
    77: "снежные зёрна",
    80: "ливень слабый",
    81: "ливень умеренный",
    82: "ливень сильный",
    85: "снегопад слабый",
    86: "снегопад сильный",
    95: "гроза",
    96: "гроза с градом",
    99: "гроза с градом сильным",
}

#: Соответствие кодов WWO (wttr.in ``weatherCode``) ближайшим WMO-кодам.
_WWO_TO_WMO = {
    113: 0, 116: 2, 119: 3, 122: 3,
    143: 45, 248: 45, 260: 45,
    176: 80, 263: 51, 266: 53, 293: 61, 296: 63, 299: 65,
    302: 63, 305: 63, 308: 65, 311: 56, 314: 57, 317: 56, 320: 73,
    323: 71, 326: 71, 329: 73, 332: 73, 335: 75, 338: 75,
    350: 66, 353: 80, 356: 81, 359: 82, 362: 66, 365: 67,
    368: 85, 371: 86, 374: 66, 377: 67,
    179: 71, 182: 66, 185: 56,
    200: 95, 386: 95, 389: 96, 392: 95, 395: 96,
    227: 75, 230: 75,
}

#: Коды осадков дождя / снега / грозы / тумана.
_RAIN_CODES = frozenset({51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82})
_SNOW_CODES = frozenset({71, 73, 75, 77, 85, 86})
_THUNDER_CODES = frozenset({95, 96, 99})
_FOG_CODES = frozenset({45, 48})


def describe_code(code: int | None) -> str:
    """Текстовое описание погоды по WMO-коду."""
    if code is None:
        return "неизвестно"
    return WEATHER_CODES.get(int(code), "неизвестно")


def precipitation_kind(code: int | None) -> str | None:
    """Возвращает вид осадков: ``дождь``/``снег``/``гроза``/``туман`` или ``None``."""
    if code is None:
        return None
    code = int(code)
    if code in _THUNDER_CODES:
        return "гроза"
    if code in _SNOW_CODES:
        return "снег"
    if code in _RAIN_CODES:
        return "дождь"
    if code in _FOG_CODES:
        return "туман"
    return None


def _plural(number: int, one: str, few: str, many: str) -> str:
    """Русское склонение существительного по числу."""
    abs_number = abs(int(number)) % 100
    last = abs_number % 10
    if 11 <= abs_number <= 19:
        return many
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def _degrees_word(temp: int) -> str:
    """Слово «градус/градуса/градусов» для (не)отрицательной температуры."""
    return _plural(temp, "градус", "градуса", "градусов")


def _meters_word(value: int) -> str:
    """Слово «метр/метра/метров» для скорости ветра."""
    return _plural(value, "метр", "метра", "метров")


def clothing_hint(
    temp: float,
    wind: float,
    precip: str | None,
    humidity: int | None = None,
) -> str:
    """Подсказка по одежде на основе погоды (без LLM).

    Возвращает одно базовое предложение по «ощущаемой» температуре и не более
    одного дополнительного предложения. Приоритет дополнения: осадки, сильный
    ветер (>= 8 м/с), высокая влажность (>= 80 %, только при ощущаемой выше
    0 °C: в мороз «сыро» не говорим). Лёгкая шапка входит в базовый
    совет для 5..10 °C и для 10..15 °C при ветре >= 4 м/с. Влажность описывается
    качественно (ткань, непромокаемость, душность), без числовой поправки:
    ``FeelsLikeC`` у wttr.in уже учитывает ветер и влажность.

    :param temp: «ощущаемая» температура, °C;
    :param wind: скорость ветра, м/с (можно дробную);
    :param precip: вид осадков (``дождь``/``снег``/``гроза``/``туман``) или ``None``;
    :param humidity: относительная влажность, % (0..100) или ``None``.
    """
    if temp <= -25:
        hint = (
            "Очень холодно - нужны пуховик, термобельё, утеплённые штаны, "
            "шапка, шарф, варежки и зимние сапоги."
        )
    elif temp <= -15:
        hint = (
            "Сильный мороз - наденьте зимнюю куртку, свитер, шапку, шарф, "
            "перчатки и тёплые сапоги."
        )
    elif temp <= -7:
        hint = (
            "Морозно - наденьте зимнюю куртку или пуховик, свитер, шапку, "
            "шарф, перчатки и тёплую обувь."
        )
    elif temp <= 0:
        hint = (
            "Холодно - наденьте тёплое пальто или куртку, свитер, шапку, "
            "шарф, перчатки и закрытую обувь."
        )
    elif temp <= 5:
        hint = (
            "Прохладно - подойдут пальто или тёплая куртка, свитер, шарф "
            "и закрытая обувь."
        )
    elif temp <= 10:
        hint = (
            "Прохладно - подойдут куртка или ветровка, свитер или толстовка, "
            "лёгкая шапка, лёгкий шарф и закрытая обувь."
        )
    elif temp <= 15:
        hint = (
            "Тепло - наденьте лёгкую куртку или худи, свитер или рубашку, "
            "джинсы и кроссовки"
        )
        if wind >= 4:
            hint += ", а также лёгкую шапку"
        hint += "."
    elif temp <= 20:
        hint = (
            "Тепло - подойдут худи или свитер, рубашка, джинсы или брюки "
            "и кроссовки."
        )
    elif temp <= 25:
        hint = (
            "Тепло - лучше футболка или рубашка, лёгкие брюки или шорты "
            "и дышащая обувь."
        )
    elif temp <= 30:
        hint = (
            "Жарко - лучше футболка или майка, шорты или юбка, сандалии, "
            "головной убор и солнцезащитные очки."
        )
    else:
        hint = (
            "Очень жарко - носите свободную лёгкую одежду, головной убор, "
            "солнцезащитные очки и пейте больше воды."
        )

    extra = ""
    if precip == "дождь":
        if wind >= 8:
            extra = (
                "Дождь и сильный ветер - дождевик вместо зонта "
                "и непромокаемая обувь."
            )
        else:
            extra = "Дождь - возьмите зонт и непромокаемую обувь."
    elif precip == "снег":
        extra = "Снег - тёплая непромокаемая обувь и перчатки."
    elif precip == "гроза":
        extra = "Гроза - лучше переждать дома."
    elif precip == "туман":
        extra = "Туман - будьте осторожны на улице."
    elif wind >= 13:
        extra = (
            "Очень сильный ветер - нужна плотная непродуваемая одежда, "
            "зонт бесполезен."
        )
    elif wind >= 8:
        if temp > 25:
            extra = "Сильный ветер - не надевайте широкополую шляпу."
        else:
            extra = "Сильный ветер - нужна ветрозащита и капюшон."
    elif humidity is not None and humidity >= 80 and temp > 0:
        if temp <= 10:
            extra = "Сыро - выбирайте непромокаемую обувь и одежду не из хлопка."
        elif temp > 20:
            extra = "Душно - выбирайте свободную дышащую одежду и пейте больше воды."
        else:
            extra = "Влажно - выбирайте дышащие ткани и непромокаемую обувь."

    return f"{hint} {extra}".strip() if extra else hint


def _wwo_to_wmo(code: Any, desc: str = "") -> int:
    """Переводит код WWO (wttr.in) в ближайший WMO-код; fallback по описанию."""
    try:
        mapped = _WWO_TO_WMO.get(int(code))
    except (TypeError, ValueError):
        mapped = None
    if mapped is not None:
        return mapped
    text = (desc or "").lower()
    if "thunder" in text:
        return 95
    if "snow" in text or "sleet" in text or "blizzard" in text:
        return 71
    if "rain" in text or "drizzle" in text or "shower" in text:
        return 61
    if "fog" in text or "mist" in text:
        return 45
    return 0


def _proxies(proxy: str | None) -> dict[str, str] | None:
    """``proxies`` для requests из строки вида ``http://host:port``.

    Пустая строка/``None`` -> ``None`` (ходить напрямую). Одна и та же запись
    отдаётся и для ``http``, и для ``https``: запросы к MET и wttr только по TLS.
    """
    value = (proxy or "").strip()
    if not value:
        return None
    return {"http": value, "https": value}


def fetch_weather(
    config: WeatherConfig,
    session: Any = None,
    coordinates: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    """Запрашивает текущую погоду: MET Norway, затем wttr.in.

    Оба ответа нормализуются к форме Open-Meteo (``{"current": {...}}``).

    :param coordinates: явные координаты ``(широта, долгота)``; ``None`` -
        взять из ``config.latitude/longitude``.
    :returns: нормализованный ответ API или ``None`` при неудаче.
    """
    if coordinates is not None:
        lat, lon = coordinates
    else:
        lat, lon = config.latitude, config.longitude
    if lat is None or lon is None:
        log.warning("Координаты погоды не заданы - запрос пропущен")
        return None

    import requests

    http = session or requests
    proxies = _proxies(config.proxy)
    budget = max(3.0, float(config.timeout))
    started = time.monotonic()

    if proxies is not None:
        # Быстрый зонд напрямую: MET ответил 200 - тоннель не нужен (и это
        # быстрее). Не вышло - ниже обычный путь через прокси.
        direct = _fetch_met(
            http,
            lat,
            lon,
            timeout=min(_DIRECT_PROBE_TIMEOUT, budget),
            proxies=None,
            attempts=1,
            quiet=True,
        )
        if direct is not None:
            log.info("MET доступен напрямую — работаю без прокси")
            return direct
        log.info("MET напрямую не ответил — запрашиваю через прокси")

    data = _fetch_met(
        http, lat, lon, timeout=min(_MET_TIMEOUT, budget), proxies=proxies
    )
    if data is not None:
        return data

    remaining = budget - (time.monotonic() - started)
    return _fetch_wttr(
        http,
        config,
        lat,
        lon,
        timeout=max(3.0, min(_WTTR_TIMEOUT, remaining)),
        proxies=proxies,
    )


def _fetch_met(
    http: Any,
    lat: float,
    lon: float,
    timeout: float,
    proxies: dict[str, str] | None = None,
    attempts: int = _MET_ATTEMPTS,
    quiet: bool = False,
) -> Optional[dict]:
    """Запрос к MET Norway (Locationforecast 2.0 compact).

    ``quiet`` - писать ошибки в DEBUG (для пробного прямого зонда, когда
    недоступность прямого пути - штатная ситуация).
    """
    params = {"lat": round(float(lat), 4), "lon": round(float(lon), 4)}
    headers = {"User-Agent": USER_AGENT}
    extra: dict[str, Any] = {"proxies": proxies} if proxies else {}
    report = log.debug if quiet else log.warning
    for attempt in range(1, max(1, attempts) + 1):
        try:
            response = http.get(
                MET_URL,
                params=params,
                headers=headers,
                timeout=timeout,
                **extra,
            )
            if response.status_code == 200:
                data = _normalize_met(response.json())
                if data is not None:
                    return data
                report("MET: ответ без ожидаемых полей")
            else:
                report("MET вернул HTTP %s", response.status_code)
        except Exception as exc:  # noqa: BLE001 - сеть бывает любой
            report("Ошибка запроса MET (попытка %d): %s", attempt, exc)
    return None


def _fetch_wttr(
    http: Any,
    config: WeatherConfig,
    lat: float,
    lon: float,
    timeout: float,
    proxies: dict[str, str] | None = None,
) -> Optional[dict]:
    """Запасной источник: wttr.in (JSON ``?format=j1``)."""
    url = f"{WTTR_URL}/{lat},{lon}"
    params = {"format": "j1"}
    headers = {"User-Agent": USER_AGENT}
    extra: dict[str, Any] = {"proxies": proxies} if proxies else {}
    for attempt in range(1, max(1, config.retries) + 1):
        try:
            response = http.get(
                url,
                params=params,
                headers=headers,
                timeout=timeout,
                **extra,
            )
            if response.status_code == 200:
                return _normalize_wttr(response.json())
            log.warning("wttr.in вернул HTTP %s", response.status_code)
        except Exception as exc:  # noqa: BLE001 - сеть бывает любой
            log.warning("Ошибка запроса wttr.in (попытка %d): %s", attempt, exc)
        if attempt < config.retries:
            time.sleep(2)

    log.error("Не удалось получить погоду ни у MET, ни у wttr.in")
    return None


def _num(value: Any) -> Optional[float]:
    """Число из JSON или ``None`` (bool не считаем числом)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _met_symbol(entry: Dict[str, Any]) -> str:
    """Код погоды MET: ближайший период (1 ч → 6 ч → 12 ч)."""
    data = entry.get("data") or {}
    for key in ("next_1_hours", "next_6_hours", "next_12_hours"):
        block = data.get(key) or {}
        summary = block.get("summary") or {}
        symbol = summary.get("symbol_code")
        if symbol:
            return str(symbol)
    return ""


def _symbol_to_wmo(symbol: str) -> int:
    """``symbol_code`` MET → ближайший WMO-код (описание и одежда)."""
    base = (symbol or "").lower()
    for suffix in ("_day", "_night", "_polartwilight"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    mapped = _MET_SYMBOL_TO_WMO.get(base)
    if mapped is not None:
        return mapped
    if "thunder" in base:
        return 95
    if "sleet" in base:
        return 66
    if "snow" in base:
        return 71 if "light" in base else 75 if "heavy" in base else 73
    if "rain" in base:
        return 61 if "light" in base else 65 if "heavy" in base else 63
    if "drizzle" in base:
        return 51
    if "fog" in base:
        return 45
    if "partlycloudy" in base:
        return 2
    if "cloudy" in base:
        return 3
    if "fair" in base:
        return 1
    return 0


def _apparent_temperature(temp: float, wind_ms: float) -> float:
    """Ощущаемая температура: wind chill на холоде, иначе фактическая.

    MET не отдаёт «ощущается как», поэтому на морозе считаем по формуле
    Environment Canada (справедлива при T ≤ 10 °C и ветре > 1.3 м/с).
    """
    if temp > 10.0 or wind_ms <= 1.3:
        return temp
    speed = wind_ms * 3.6
    chill = (
        13.12
        + 0.6215 * temp
        - 11.37 * (speed ** 0.16)
        + 0.3965 * temp * (speed ** 0.16)
    )
    return round(min(temp, chill), 1)


def _normalize_met(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Приводит ответ MET Norway к форме Open-Meteo."""
    try:
        entry = data["properties"]["timeseries"][0]
        details = entry["data"]["instant"]["details"]
    except (KeyError, IndexError, TypeError):
        return None
    temp = _num(details.get("air_temperature"))
    if temp is None:
        return None
    wind = _num(details.get("wind_speed")) or 0.0
    humidity = _num(details.get("relative_humidity"))
    if humidity is not None:
        humidity = max(0, min(100, int(round(humidity))))

    return {
        "current": {
            "temperature_2m": round(temp, 1),
            "apparent_temperature": _apparent_temperature(temp, wind),
            "wind_speed_10m": round(wind, 1),
            "weather_code": _symbol_to_wmo(_met_symbol(entry)),
            "relative_humidity_2m": humidity,
        },
        "source": "met",
    }


def _normalize_wttr(data: dict[str, Any]) -> dict[str, Any] | None:
    """Приводит ответ wttr.in к форме Open-Meteo."""
    conditions = data.get("current_condition") or []
    if not conditions:
        return None
    cc = conditions[0]
    try:
        temp = float(cc.get("temp_C", 0) or 0)
        feels = float(cc.get("FeelsLikeC", temp) or temp)
        wind_ms = float(cc.get("windspeedKmph", 0) or 0) / 3.6
    except (TypeError, ValueError):
        return None
    humidity: int | None
    try:
        humidity = int(float(cc["humidity"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        humidity = None
    else:
        humidity = max(0, min(100, humidity))
    desc = ""
    weather_desc = cc.get("weatherDesc") or []
    if weather_desc:
        desc = weather_desc[0].get("value", "")
    code = _wwo_to_wmo(cc.get("weatherCode"), desc)
    return {
        "current": {
            "temperature_2m": temp,
            "apparent_temperature": feels,
            "wind_speed_10m": wind_ms,
            "weather_code": code,
            "relative_humidity_2m": humidity,
        }
    }


def format_weather(data: dict[str, Any] | None) -> str:
    """Превращает ответ Open-Meteo в произносимую фразу на русском."""
    if not data:
        return "Не удалось получить данные о погоде."

    current = data.get("current") or {}
    temp = round(float(current.get("temperature_2m", 0)))
    feels_like = round(float(current.get("apparent_temperature", temp)))
    wind_raw = float(current.get("wind_speed_10m", 0) or 0)
    wind = round(wind_raw)
    humidity = current.get("relative_humidity_2m")
    code = current.get("weather_code")

    description = describe_code(code)
    precip = precipitation_kind(code)
    hint = clothing_hint(feels_like, wind_raw, precip, humidity)

    return (
        f"Сейчас на улице {description}. "
        f"Температура воздуха {temp} {_degrees_word(temp)}, "
        f"ощущается как {feels_like} {_degrees_word(feels_like)}. "
        f"Ветер {wind} {_meters_word(wind)} в секунду. {hint}"
    )


def _run_refresh_command(command: str) -> bool:
    """Запустить команду прогрева прокси в фоне (не блокируя запрос погоды)."""
    try:
        subprocess.Popen(
            shlex.split(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except Exception:  # noqa: BLE001 - прогрев не должен ломать запрос погоды
        log.warning("Не удалось запустить прогрев прокси", exc_info=True)
        return False


def _maybe_refresh_proxy(cfg: Config) -> None:
    """После неудачи погоды запустить «прогрев» прокси (если настроен).

    Команда - ``weather.refresh_command`` (на Pi 3: ``sudo -n systemctl start
    --no-block vpngw-refresh.service``). Запускается в фоне; повтор не чаще
    раза в :data:`_REFRESH_COOLDOWN` секунд (отметка ``.weather-refresh.last``
    в каталоге данных). Без ``weather.proxy`` прогрев не нужен.
    """
    weather_cfg = getattr(cfg, "weather", None)
    command = str(getattr(weather_cfg, "refresh_command", "") or "").strip()
    proxy = str(getattr(weather_cfg, "proxy", "") or "").strip()
    if not command or not proxy:
        return
    data_dir = getattr(getattr(cfg, "paths", None), "data_dir", None)
    stamp = os.path.join(str(data_dir), ".weather-refresh.last") if data_dir else None
    now = time.time()
    if stamp:
        try:
            if os.path.exists(stamp) and now - os.path.getmtime(stamp) < _REFRESH_COOLDOWN:
                log.info("Погода недоступна; прогрев прокси уже запускали недавно")
                return
        except OSError:
            log.debug("не удалось прочитать отметку прогрева", exc_info=True)
    log.warning("Погода недоступна — запускаю прогрев прокси: %s", command)
    if not _run_refresh_command(command):
        return
    if stamp:
        try:
            os.makedirs(os.path.dirname(stamp), exist_ok=True)
            with open(stamp, "a", encoding="utf-8"):
                pass
            os.utime(stamp, (now, now))
        except OSError:
            log.debug("не удалось записать отметку прогрева", exc_info=True)


def get_weather_text(
    cfg: Config,
    session: Any = None,
    coordinates: Optional[Tuple[float, float]] = None,
) -> str:
    """Готовый текст о погоде для озвучки.

    ``coordinates`` - уже разрешённые координаты (``geo.json`` → конфиг).
    Если не переданы, разрешаются здесь; веб-обработчик передаёт их, чтобы
    не читать ``geo.json`` дважды на один запрос. При полной неудаче (оба
    источника) запускается автопрогрев прокси, если он настроен.
    """
    if coordinates is None:
        coordinates = resolve_coordinates(cfg)
    data = fetch_weather(cfg.weather, session=session, coordinates=coordinates)
    if data is None:
        _maybe_refresh_proxy(cfg)
    return format_weather(data)
