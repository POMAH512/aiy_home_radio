"""Тесты погоды: rule-based подсказка по одежде и форматирование (без сети)."""

from __future__ import annotations

import pytest

from radio import weather


def test_describe_code_known_and_unknown() -> None:
    """Описание WMO-кода и запасное «неизвестно»."""
    assert weather.describe_code(0) == "ясно"
    assert weather.describe_code(61) == "дождь слабый"
    assert weather.describe_code(12345) == "неизвестно"
    assert weather.describe_code(None) == "неизвестно"


def test_precipitation_kind() -> None:
    """Классификация осадков по коду."""
    assert weather.precipitation_kind(95) == "гроза"
    assert weather.precipitation_kind(71) == "снег"
    assert weather.precipitation_kind(61) == "дождь"
    assert weather.precipitation_kind(45) == "туман"
    assert weather.precipitation_kind(0) is None


def test_clothing_hint_cold() -> None:
    """Сильный мороз -> тёплая одежда."""
    hint = weather.clothing_hint(-25, 3, None)
    assert "Очень холодно" in hint
    assert "пуховик" in hint


def test_clothing_hint_cool() -> None:
    """Прохладная погода -> пальто/ветровка."""
    hint = weather.clothing_hint(5, 2, None)
    assert "пальто" in hint


def test_clothing_hint_warm() -> None:
    """Тёплая погода -> свитер/толстовка."""
    hint = weather.clothing_hint(15, 1, None)
    assert "свитер" in hint


def test_clothing_hint_hot() -> None:
    """Жара -> лёгкая одежда."""
    hint = weather.clothing_hint(27, 1, None)
    assert "футболка" in hint


def test_clothing_hint_very_hot() -> None:
    """Экстремальная жара -> солнцезащита."""
    hint = weather.clothing_hint(35, 1, None)
    assert "Очень жарко" in hint


def test_clothing_hint_wind_and_rain() -> None:
    """Умеренный ветер и дождь добавляют свои советы."""
    hint = weather.clothing_hint(10, 5, "дождь")
    assert "зонт" in hint
    assert "непромокаемую обувь" in hint


def test_clothing_hint_snow_thunder_fog() -> None:
    """Снег, гроза и туман дают корректные советы."""
    assert "снег" in weather.clothing_hint(0, 1, "снег").lower()
    assert "гроза" in weather.clothing_hint(20, 1, "гроза").lower()
    assert "туман" in weather.clothing_hint(15, 1, "туман").lower()


def test_clothing_hint_backwards_compatible_three_args() -> None:
    """Старый вызов с тремя аргументами продолжает работать."""
    assert weather.clothing_hint(15, 1, None) == weather.clothing_hint(
        15, 1, None, None
    )
    assert "свитер" in weather.clothing_hint(15, 1, None)


def test_clothing_hint_temperature_band_boundaries() -> None:
    """Границы температурных диапазонов дают ожидаемые ключевые слова."""
    cases = [
        (-25, "Очень холодно"),
        (-15, "Сильный мороз"),
        (-7, "Морозно"),
        (0, "Холодно"),
        (5, "пальто"),
        (10, "ветровка"),
        (15, "худи"),
        (20, "брюки"),
        (25, "шорты"),
        (30, "сандалии"),
    ]
    for temp, keyword in cases:
        assert keyword in weather.clothing_hint(temp, 1, None), temp


def test_clothing_hint_below_zero_has_no_second_cool_phrase() -> None:
    """При -5 нет дублирующего «Прохладно», а +9 не говорит про пальто."""
    cold = weather.clothing_hint(-5, 1, None)
    assert "Холодно" in cold
    assert "Прохладно" not in cold
    assert "пальто" not in weather.clothing_hint(9, 1, None)


def test_clothing_hint_light_hat() -> None:
    """Лёгкая шапка: 5..10 °C всегда, 10..15 °C при ветре >= 4 м/с."""
    assert "лёгкая шапка" in weather.clothing_hint(9, 3, None)
    assert "лёгкую шапку" in weather.clothing_hint(12, 5, None)
    assert "шапк" not in weather.clothing_hint(12, 3, None)
    assert "шапк" not in weather.clothing_hint(5, 3, None)


def test_clothing_hint_wind_boundaries() -> None:
    """Ветер 4..7 м/с не даёт ветрозащиты, 8..12 - даёт, >=13 - очень сильный."""
    for wind in (3, 4, 7):
        hint = weather.clothing_hint(15, wind, None)
        assert "Сильный ветер" not in hint
        assert "Очень сильный ветер" not in hint
        assert "ветрозащита" not in hint

    for wind in (8, 12):
        hint = weather.clothing_hint(15, wind, None)
        assert "Сильный ветер" in hint
        assert "ветрозащита" in hint

    strong = weather.clothing_hint(15, 13, None)
    assert "Очень сильный ветер" in strong
    assert "зонт бесполезен" in strong


def test_clothing_hint_strong_wind_and_heat() -> None:
    """При жаре и сильном ветре советует не надевать широкополую шляпу."""
    hint = weather.clothing_hint(30, 8, None)
    assert "широкополую шляпу" in hint


def test_clothing_hint_humidity_cold() -> None:
    """Высокая влажность в холоде даёт совет «Сыро», низкая - ничего."""
    for humidity in (20, 50, 75):
        hint = weather.clothing_hint(5, 1, None, humidity)
        assert "Сыро" not in hint
        assert "Влажно" not in hint
        assert "Душно" not in hint

    assert "Сыро" in weather.clothing_hint(5, 1, None, 90)


def test_clothing_hint_humidity_heat() -> None:
    """Высокая влажность в жаре даёт совет «Душно»."""
    for humidity in (20, 50, 75):
        hint = weather.clothing_hint(25, 1, None, humidity)
        assert "Сыро" not in hint
        assert "Влажно" not in hint
        assert "Душно" not in hint

    assert "Душно" in weather.clothing_hint(25, 1, None, 90)


def test_clothing_hint_humidity_mild() -> None:
    """В диапазоне 10..20 °C высокая влажность даёт совет «Влажно»."""
    assert "Влажно" in weather.clothing_hint(15, 1, None, 90)
    assert "Влажно" not in weather.clothing_hint(15, 1, None, 75)


def test_clothing_hint_humidity_priority() -> None:
    """Осадки и сильный ветер важнее влажности."""
    rainy = weather.clothing_hint(5, 1, "дождь", 90)
    assert "зонт" in rainy
    assert "Сыро" not in rainy

    windy = weather.clothing_hint(5, 10, None, 90)
    assert "ветрозащита" in windy
    assert "Сыро" not in windy


def test_clothing_hint_rain_with_strong_wind() -> None:
    """Дождь при ветре >= 8 м/с советует дождевик."""
    hint = weather.clothing_hint(10, 8, "дождь")
    assert "дождевик" in hint
    assert "Дождь и сильный ветер" in hint


def test_clothing_hint_short_for_tts() -> None:
    """Подсказка короткая: не больше двух предложений и 35 слов."""
    cases = [
        (35, 13, "гроза", 90),
        (-30, 14, "снег", 90),
        (-5, 1, "дождь", 90),
        (5, 1, None, 90),
        (15, 8, None, 90),
        (30, 8, None, 90),
        (10, 12, "дождь", 90),
        (20, 1, "туман", 90),
    ]
    for temp, wind, precip, humidity in cases:
        hint = weather.clothing_hint(temp, wind, precip, humidity)
        assert hint.count(".") <= 2, hint
        assert len(hint.split()) <= 35, hint


def _wttr_data(**overrides: object) -> dict:
    """Минимальный ответ wttr.in для проверки нормализации."""
    current: dict[str, object] = {
        "temp_C": "10",
        "FeelsLikeC": "8",
        "windspeedKmph": "36",
        "humidity": "75",
        "weatherCode": "113",
        "weatherDesc": [{"value": "Sunny"}],
    }
    current.update(overrides)
    return {"current_condition": [current]}


def test_normalize_wttr_humidity() -> None:
    """Влажность и дробный ветер попадают в нормализованный ответ."""
    data = weather._normalize_wttr(_wttr_data())
    assert data is not None
    current = data["current"]
    assert current["relative_humidity_2m"] == 75
    assert current["wind_speed_10m"] == pytest.approx(10.0)
    assert isinstance(current["wind_speed_10m"], float)
    assert current["temperature_2m"] == 10.0
    assert current["apparent_temperature"] == 8.0


def test_normalize_wttr_wind_is_not_rounded() -> None:
    """Скорость ветра хранится без округления."""
    data = weather._normalize_wttr(_wttr_data(windspeedKmph="10"))
    assert data is not None
    assert data["current"]["wind_speed_10m"] == pytest.approx(10 / 3.6)


def test_normalize_wttr_missing_humidity() -> None:
    """Отсутствующая влажность -> None, без падения."""
    raw = _wttr_data()
    del raw["current_condition"][0]["humidity"]
    data = weather._normalize_wttr(raw)
    assert data is not None
    assert data["current"]["relative_humidity_2m"] is None


def test_normalize_wttr_invalid_humidity() -> None:
    """Некорректная влажность -> None."""
    data = weather._normalize_wttr(_wttr_data(humidity="abc"))
    assert data is not None
    assert data["current"]["relative_humidity_2m"] is None


def test_normalize_wttr_clamps_humidity() -> None:
    """Влажность ограничивается диапазоном 0..100."""
    high = weather._normalize_wttr(_wttr_data(humidity="150"))
    low = weather._normalize_wttr(_wttr_data(humidity="-5"))
    assert high is not None
    assert low is not None
    assert high["current"]["relative_humidity_2m"] == 100
    assert low["current"]["relative_humidity_2m"] == 0


def test_format_weather_none() -> None:
    """Без данных возвращается понятная фраза."""
    assert "Не удалось" in weather.format_weather(None)


def test_format_weather_sample() -> None:
    """Форматирование корректного ответа Open-Meteo."""
    data = {
        "current": {
            "temperature_2m": 10,
            "apparent_temperature": 8,
            "wind_speed_10m": 3,
            "weather_code": 61,
        }
    }
    text = weather.format_weather(data)
    assert "Сейчас на улице" in text
    assert "дождь" in text
    assert "градус" in text
    assert "зонт" in text


def test_format_weather_passes_humidity() -> None:
    """Влажность из ответа доходит до подсказки по одежде."""
    data = {
        "current": {
            "temperature_2m": 8,
            "apparent_temperature": 8,
            "wind_speed_10m": 2.0,
            "weather_code": 0,
            "relative_humidity_2m": 90,
        }
    }
    text = weather.format_weather(data)
    assert "Сыро" in text


def test_format_weather_uses_raw_wind_for_hint() -> None:
    """В подсказке - дробный ветер, в озвучке - округлённый."""
    data = {
        "current": {
            "temperature_2m": 15,
            "apparent_temperature": 15,
            "wind_speed_10m": 7.9,
            "weather_code": 0,
            "relative_humidity_2m": 50,
        }
    }
    text = weather.format_weather(data)
    assert "Ветер 8 метров в секунду." in text
    assert "Сильный ветер" not in text


def test_get_weather_text_without_coords() -> None:
    """Без координат (geo выключен и конфиг пуст) запрос не выполняется."""
    from radio.config import Config

    cfg = Config()
    cfg.geo.enabled = False
    assert cfg.weather.configured is False
    assert "Не удалось" in weather.get_weather_text(cfg)


def _met_data(**overrides: object) -> dict:
    """Минимальный ответ MET Norway (Locationforecast 2.0 compact)."""
    details: dict[str, object] = {
        "air_temperature": 8.0,
        "wind_speed": 3.0,
        "relative_humidity": 75.0,
    }
    details.update(overrides)
    return {
        "properties": {
            "timeseries": [
                {
                    "data": {
                        "instant": {"details": details},
                        "next_1_hours": {
                            "summary": {"symbol_code": "partlycloudy_day"}
                        },
                    }
                }
            ]
        }
    }


class _FakeResponse:
    """Ответ HTTP-клиента с заданным телом."""

    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    """Сессия requests-совместимая: MET отдаёт свой ответ, остальное - wttr."""

    def __init__(self, met: dict | None = None, wttr: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.kwargs: list[dict] = []
        self._met = _met_data() if met is None else met
        self._wttr = _wttr_data() if wttr is None else wttr

    @property
    def urls(self) -> list[str]:
        return [url for url, _params in self.calls]

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        self.kwargs.append(dict(kwargs))
        if url.startswith(weather.MET_URL):
            return _FakeResponse(self._met)
        return _FakeResponse(self._wttr)


def test_normalize_met_sample() -> None:
    """Ответ MET нормализуется в форму Open-Meteo."""
    data = weather._normalize_met(_met_data())
    assert data is not None
    current = data["current"]
    assert current["temperature_2m"] == 8.0
    assert current["weather_code"] == 2  # partlycloudy
    assert current["relative_humidity_2m"] == 75
    assert current["wind_speed_10m"] == 3.0
    # wind chill при +8 °C и 3 м/с - не выше фактической
    assert current["apparent_temperature"] <= 8.0


def test_normalize_met_rejects_garbage() -> None:
    """Пустой/битый ответ MET -> None (уходим на запасной источник)."""
    assert weather._normalize_met({}) is None
    assert weather._normalize_met({"properties": {"timeseries": []}}) is None


def test_met_symbol_to_wmo() -> None:
    """Коды MET (с суффиксом времени суток) переводятся в WMO."""
    cases = {
        "clearsky_day": 0,
        "clearsky_night": 0,
        "fair_polartwilight": 1,
        "partlycloudy_night": 2,
        "cloudy": 3,
        "fog": 45,
        "lightrain": 61,
        "rain": 63,
        "heavyrain": 65,
        "lightrainshowers_day": 80,
        "lightsnow": 71,
        "snow": 73,
        "heavysnow": 75,
        "sleet": 66,
        "rainandthunder": 95,
    }
    for symbol, expected in cases.items():
        assert weather._symbol_to_wmo(symbol) == expected, symbol


def test_apparent_temperature_wind_chill() -> None:
    """На морозе с ветром ощущается холоднее; в тепле - как есть."""
    assert weather._apparent_temperature(20.0, 5.0) == 20.0
    assert weather._apparent_temperature(5.0, 0.5) == 5.0
    assert weather._apparent_temperature(-10.0, 5.0) < -10.0


def _weather_config(lat: float, lon: float):
    from radio.config import Config

    cfg = Config()
    cfg.geo.enabled = False
    cfg.weather.latitude = lat
    cfg.weather.longitude = lon
    return cfg


def test_get_weather_text_uses_config_coordinates() -> None:
    """Без geo.json координаты уходят в MET из конфига."""
    session = _FakeSession()
    text = weather.get_weather_text(_weather_config(55.75, 37.62), session=session)
    assert session.calls[0][0] == weather.MET_URL
    assert session.calls[0][1] == {"lat": 55.75, "lon": 37.62}
    assert "Сейчас на улице" in text


def test_get_weather_text_uses_geo_coordinates(tmp_path) -> None:
    """geo.json приоритетнее координат из конфига."""
    import json

    geo_file = tmp_path / "geo.json"
    geo_file.write_text(
        json.dumps({"city": "Пенза", "coordinates": {"lat": 53.2, "lon": 45.0}}),
        encoding="utf-8",
    )
    cfg = _weather_config(55.75, 37.62)
    cfg.geo.enabled = True
    cfg.geo.out_file = geo_file
    session = _FakeSession()
    weather.get_weather_text(cfg, session=session)
    assert session.calls[0] == (weather.MET_URL, {"lat": 53.2, "lon": 45.0})


def test_weather_falls_back_to_wttr_when_met_broken() -> None:
    """MET отдал мусор - берём wttr.in."""
    session = _FakeSession(met={})
    text = weather.get_weather_text(_weather_config(55.75, 37.62), session=session)
    assert any(url.startswith(weather.WTTR_URL) for url in session.urls)
    assert "Сейчас на улице" in text


def test_weather_without_proxy_goes_direct() -> None:
    """Без weather.proxy запросы идут напрямую (proxies не передаётся)."""
    session = _FakeSession()
    weather.get_weather_text(_weather_config(55.75, 37.62), session=session)
    assert all("proxies" not in kwargs for kwargs in session.kwargs)


def test_weather_proxy_passed_to_met_and_wttr() -> None:
    """weather.proxy уходит в requests и для MET, и для запасного wttr.

    На Pi 3 ``api.met.no`` напрямую не отвечает (TCP-таймаут), поэтому погода
    идёт через ``http://127.0.0.1:12334`` - SSH-туннель до Hiddify на Pi 5.
    """
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "http://127.0.0.1:12334"
    session = _FakeSession(met={})
    weather.get_weather_text(cfg, session=session)
    expected = {
        "http": "http://127.0.0.1:12334",
        "https": "http://127.0.0.1:12334",
    }
    assert session.kwargs[0]["proxies"] == expected  # первый заход - MET
    assert any(url.startswith(weather.WTTR_URL) for url in session.urls)
    assert session.kwargs[-1]["proxies"] == expected  # запасной - wttr.in


def test_weather_proxy_blank_means_direct() -> None:
    """Пустой/пробельный proxy воспринимается как «напрямую»."""
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "   "
    session = _FakeSession()
    weather.get_weather_text(cfg, session=session)
    assert all("proxies" not in kwargs for kwargs in session.kwargs)


def test_plural_forms() -> None:
    """Русские склонения «градус/градуса/градусов»."""
    assert weather._degrees_word(1) == "градус"
    assert weather._degrees_word(3) == "градуса"
    assert weather._degrees_word(5) == "градусов"
    assert weather._degrees_word(21) == "градус"
    assert weather._degrees_word(11) == "градусов"
