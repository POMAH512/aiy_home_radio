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


def test_clothing_hint_humidity_skipped_in_frost() -> None:
    """При ощущаемой ≤ 0 °C «Сыро» не говорим даже при влажности 90 %."""
    for temp in (-30, -10, -5, 0):
        hint = weather.clothing_hint(temp, 1, None, 90)
        assert "Сыро" not in hint, temp
        assert "Влажно" not in hint, temp
        assert "Душно" not in hint, temp
    assert "Сыро" in weather.clothing_hint(1, 1, None, 90)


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


def test_format_weather_no_damp_advice_in_frost() -> None:
    """В мороз влажность 90 % не добавляет совет «Сыро»."""
    data = {
        "current": {
            "temperature_2m": -5,
            "apparent_temperature": -10,
            "wind_speed_10m": 2.0,
            "weather_code": 0,
            "relative_humidity_2m": 90,
        }
    }
    text = weather.format_weather(data)
    assert "Морозно" in text
    assert "Сыро" not in text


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

    def __init__(
        self,
        met: dict | None = None,
        wttr: dict | None = None,
        direct_error: bool = False,
        proxy_error: bool = False,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.kwargs: list[dict] = []
        self.timeouts: list[float | None] = []
        self._met = _met_data() if met is None else met
        self._wttr = _wttr_data() if wttr is None else wttr
        self._direct_error = direct_error
        self._proxy_error = proxy_error

    @property
    def urls(self) -> list[str]:
        return [url for url, _params in self.calls]

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        self.kwargs.append(dict(kwargs))
        self.timeouts.append(timeout)
        proxied = bool(kwargs.get("proxies"))
        if not proxied and self._direct_error:
            raise OSError("direct blocked")
        if proxied and self._proxy_error:
            raise OSError("proxy blocked")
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


def test_weather_prefers_direct_when_it_works() -> None:
    """Прямой MET ответил 200 - тоннель не нужен, даже если прокси задан."""
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "http://127.0.0.1:12335"
    session = _FakeSession()
    text = weather.get_weather_text(cfg, session=session)
    assert "Сейчас на улице" in text
    assert len(session.calls) == 1
    assert all("proxies" not in kwargs for kwargs in session.kwargs)
    assert session.timeouts[0] <= weather._DIRECT_PROBE_TIMEOUT


def test_weather_uses_proxy_when_direct_fails() -> None:
    """Прямой путь недоступен, прокси работает - MET идёт через прокси."""
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "http://127.0.0.1:12335"
    session = _FakeSession(direct_error=True)
    text = weather.get_weather_text(cfg, session=session)
    assert "Сейчас на улице" in text
    expected = {
        "http": "http://127.0.0.1:12335",
        "https": "http://127.0.0.1:12335",
    }
    assert "proxies" not in session.kwargs[0]  # сначала короткий прямой зонд
    assert session.kwargs[1]["proxies"] == expected


def test_weather_proxy_fallback_passed_to_met_and_wttr() -> None:
    """Прямой путь недоступен: weather.proxy уходит и в MET, и в запасной wttr."""
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "http://127.0.0.1:12335"
    cfg.weather.retries = 1
    session = _FakeSession(met={}, direct_error=True)
    weather.get_weather_text(cfg, session=session)
    expected = {
        "http": "http://127.0.0.1:12335",
        "https": "http://127.0.0.1:12335",
    }
    assert "proxies" not in session.kwargs[0]  # прямой зонд
    assert session.kwargs[1]["proxies"] == expected  # MET через прокси
    assert any(url.startswith(weather.WTTR_URL) for url in session.urls)
    assert session.kwargs[-1]["proxies"] == expected  # запасной - wttr.in


def test_weather_proxy_blank_means_direct() -> None:
    """Пустой/пробельный proxy воспринимается как «напрямую»."""
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "   "
    session = _FakeSession()
    weather.get_weather_text(cfg, session=session)
    assert all("proxies" not in kwargs for kwargs in session.kwargs)


# --- автозапуск «прогрева» прокси после неудачи погоды ---------------------

_REFRESH_CMD = "sudo -n systemctl start --no-block vpngw-refresh.service"


def _refresh_cfg(tmp_path, command: str | None = _REFRESH_CMD):
    cfg = _weather_config(55.75, 37.62)
    cfg.weather.proxy = "http://127.0.0.1:12335"
    cfg.weather.refresh_command = command
    cfg.weather.retries = 1
    cfg.paths.data_dir = tmp_path
    return cfg


def test_weather_failure_triggers_proxy_refresh(tmp_path, monkeypatch) -> None:
    """Оба источника упали - один раз запускаем команду прогрева прокси."""
    calls: list[str] = []

    def _fake_run(command: str) -> bool:
        calls.append(command)
        return True

    monkeypatch.setattr(weather, "_run_refresh_command", _fake_run)
    cfg = _refresh_cfg(tmp_path)
    session = _FakeSession(direct_error=True, proxy_error=True)
    text = weather.get_weather_text(cfg, session=session, coordinates=(55.75, 37.62))
    assert "Не удалось" in text
    assert calls == [_REFRESH_CMD]
    assert (tmp_path / ".weather-refresh.last").exists()


def test_weather_refresh_is_rate_limited(tmp_path, monkeypatch) -> None:
    """Повторные неудачи в течение 20 минут не запускают refresh заново."""
    calls: list[str] = []
    monkeypatch.setattr(
        weather,
        "_run_refresh_command",
        lambda command: calls.append(command) or True,
    )
    cfg = _refresh_cfg(tmp_path)
    session = _FakeSession(direct_error=True, proxy_error=True)
    for _ in range(2):
        weather.get_weather_text(cfg, session=session, coordinates=(55.75, 37.62))
    assert len(calls) == 1


def test_weather_refresh_not_triggered_on_success(tmp_path, monkeypatch) -> None:
    """Погода получена - прогрев не нужен."""
    calls: list[str] = []
    monkeypatch.setattr(
        weather,
        "_run_refresh_command",
        lambda command: calls.append(command) or True,
    )
    cfg = _refresh_cfg(tmp_path)
    weather.get_weather_text(
        cfg, session=_FakeSession(), coordinates=(55.75, 37.62)
    )
    assert calls == []


def test_weather_failure_without_refresh_command_does_nothing(tmp_path, monkeypatch) -> None:
    """Без weather.refresh_command неудача погоды не запускает ничего."""
    calls: list[str] = []
    monkeypatch.setattr(
        weather,
        "_run_refresh_command",
        lambda command: calls.append(command) or True,
    )
    cfg = _refresh_cfg(tmp_path, command=None)
    session = _FakeSession(direct_error=True, proxy_error=True)
    weather.get_weather_text(cfg, session=session, coordinates=(55.75, 37.62))
    assert calls == []
    assert not (tmp_path / ".weather-refresh.last").exists()


def test_run_refresh_command_spawns_in_background(monkeypatch) -> None:
    """Команда прогрева режется на argv и запускается без ожидания."""
    spawned: list[list[str]] = []

    def _fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return object()

    monkeypatch.setattr(weather.subprocess, "Popen", _fake_popen)
    assert weather._run_refresh_command(_REFRESH_CMD) is True
    assert spawned == [
        ["sudo", "-n", "systemctl", "start", "--no-block", "vpngw-refresh.service"]
    ]


def test_plural_forms() -> None:
    """Русские склонения «градус/градуса/градусов»."""
    assert weather._degrees_word(1) == "градус"
    assert weather._degrees_word(3) == "градуса"
    assert weather._degrees_word(5) == "градусов"
    assert weather._degrees_word(21) == "градус"
    assert weather._degrees_word(11) == "градусов"
