"""Тесты погоды: rule-based подсказка по одежде и форматирование (без сети)."""

from __future__ import annotations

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
    assert "куртка" in hint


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
    """Ветер и дождь добавляют свои советы."""
    hint = weather.clothing_hint(10, 12, "дождь")
    assert "ветрозащита" in hint
    assert "зонт" in hint


def test_clothing_hint_snow_thunder_fog() -> None:
    """Снег, гроза и туман дают корректные советы."""
    assert "снег" in weather.clothing_hint(0, 1, "снег").lower()
    assert "гроза" in weather.clothing_hint(20, 1, "гроза").lower()
    assert "туман" in weather.clothing_hint(15, 1, "туман").lower()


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


def test_get_weather_text_without_coords() -> None:
    """Без координат запрос не выполняется и возвращается фраза-заглушка."""
    from radio.config import WeatherConfig

    config = WeatherConfig()
    assert config.configured is False
    assert "Не удалось" in weather.get_weather_text(config)


def test_plural_forms() -> None:
    """Русские склонения «градус/градуса/градусов»."""
    assert weather._degrees_word(1) == "градус"
    assert weather._degrees_word(3) == "градуса"
    assert weather._degrees_word(5) == "градусов"
    assert weather._degrees_word(21) == "градус"
    assert weather._degrees_word(11) == "градусов"
