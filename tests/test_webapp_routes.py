"""Маршруты Flask-приложения: снимок url_map и сценарии API.

Снимок защищает от случайного изменения URL, методов и имён endpoint'ов (от них
зависят ``url_for`` в шаблонах). Сценарные тесты идут через Flask test client:
загрузка файла, объявления, ``/api/weather`` и ``/api/now`` при упавшем MPD.
Настоящий MPD, geoaddr и сеть не поднимаются: приложение собирается с временными
каталогами, погода и геоданные подменяются.
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest

from radio import weather as weather_mod
from radio import webapp as webapp_mod
from radio.config import Config, PathsConfig

#: Ожидаемая таблица маршрутов: ``"METHODS путь endpoint"``, отсортированная.
#: ``static`` исключён: его правила задаёт сам Flask.
EXPECTED_ROUTES = [
    "DELETE,OPTIONS /api/playlist/<path:name> api_delete",
    "GET,HEAD,OPTIONS / index",
    "GET,HEAD,OPTIONS /api/audio api_audio",
    "GET,HEAD,OPTIONS /api/boot api_boot",
    "GET,HEAD,OPTIONS /api/holidays api_holidays",
    "GET,HEAD,OPTIONS /api/now api_now",
    "GET,HEAD,OPTIONS /api/orders api_orders",
    "GET,HEAD,OPTIONS /api/playlist api_playlist",
    "GET,HEAD,OPTIONS /api/stations api_stations",
    "GET,HEAD,OPTIONS /api/status api_status",
    "GET,HEAD,OPTIONS /api/weather api_weather",
    "OPTIONS,POST /api/announce api_announce",
    "OPTIONS,POST /api/next api_next",
    "OPTIONS,POST /api/order api_order",
    "OPTIONS,POST /api/orders/remove api_orders_remove",
    "OPTIONS,POST /api/pause api_pause",
    "OPTIONS,POST /api/play api_play",
    "OPTIONS,POST /api/play/station/<station_id> api_play_station",
    "OPTIONS,POST /api/playlist api_upload",
    "OPTIONS,POST /api/playlist/<path:name>/play api_play_track",
    "OPTIONS,POST /api/playlist/sync api_playlist_sync",
    "OPTIONS,POST /api/prev api_prev",
    "OPTIONS,POST /api/source api_source",
    "OPTIONS,POST /api/stop api_stop",
    "OPTIONS,POST /api/volume api_volume",
]


def _app_cfg(tmp_path: Path):
    """Приложение с временными каталогами и без фонового автоплея."""
    cfg = Config()
    cfg.paths = PathsConfig(
        root=Path(tmp_path),
        data_dir=Path(tmp_path) / "data",
        music_dir=Path(tmp_path) / "library",
        voice_cache_dir=Path(tmp_path) / "vc",
        sounds_dir=Path(tmp_path) / "sounds",
        holiday_file=Path(tmp_path) / "holidays.txt",
        birthday_file=Path(tmp_path) / "birthdays.txt",
        schedule_file=Path(tmp_path) / "schedule.txt",
        log_dir=Path(tmp_path) / "logs",
    )
    cfg.autoplay.enabled = False
    return webapp_mod.create_app(cfg), cfg


def _app(tmp_path: Path):
    """Приложение с временными каталогами и без фонового автоплея."""
    return _app_cfg(tmp_path)[0]


def _route_table(app) -> list:
    """Отсортированные строки ``"METHODS путь endpoint"`` без ``static``."""
    return sorted(
        "{methods} {rule} {endpoint}".format(
            methods=",".join(sorted(rule.methods)),
            rule=rule.rule,
            endpoint=rule.endpoint,
        )
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static"
    )


def test_url_map_snapshot(tmp_path) -> None:
    """Таблица маршрутов совпадает со снимком целиком."""
    app = _app(tmp_path)

    assert _route_table(app) == EXPECTED_ROUTES


# --- POST /api/playlist: загрузка файла -----------------------------------


def _parts(directory: Path):
    """Недописанные ``.part`` (включая скрытые имена ``.<file>.*.part``)."""
    if not directory.is_dir():
        return []
    return [path for path in directory.iterdir() if path.name.endswith(".part")]


def test_upload_saves_small_file(tmp_path) -> None:
    """Маленький файл: 200, файл лежит в music_dir, ``.part`` не остался."""
    app, cfg = _app_cfg(tmp_path)

    response = app.test_client().post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"mp3-payload"), "track.mp3")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "name": "track.mp3"}
    target = cfg.paths.music_dir / "track.mp3"
    assert target.read_bytes() == b"mp3-payload"
    assert _parts(cfg.paths.music_dir) == []


def test_upload_rejects_bad_extension(tmp_path) -> None:
    """Недопустимое расширение: 400, файла и ``.part`` нет."""
    app, cfg = _app_cfg(tmp_path)

    response = app.test_client().post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"script"), "track.sh")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert "Неподдерживаемый формат" in response.get_json()["error"]
    assert not cfg.paths.music_dir.exists() or list(cfg.paths.music_dir.iterdir()) == []


def test_upload_too_large_returns_json_413(tmp_path) -> None:
    """Превышение MAX_CONTENT_LENGTH: JSON 413 (не HTML), файла нет."""
    app, cfg = _app_cfg(tmp_path)
    app.config["MAX_CONTENT_LENGTH"] = 1024  # не шлём реальные 256 МиБ в тесте

    response = app.test_client().post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"x" * 4096), "huge.mp3")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 413
    assert response.is_json
    body = response.get_json()
    assert body["ok"] is False
    assert "слишком большой" in body["error"]
    # Тело отклонено ДО маршрута: файла и .part нет.
    assert not cfg.paths.music_dir.exists() or list(cfg.paths.music_dir.iterdir()) == []


def test_upload_traversal_name_stays_inside_music_dir(tmp_path) -> None:
    """``../`` в имени не выходит за music_dir: берётся только basename."""
    app, cfg = _app_cfg(tmp_path)

    response = app.test_client().post(
        "/api/playlist",
        data={"file": (io.BytesIO(b"audio"), "../../escape.mp3")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    target = cfg.paths.music_dir / "escape.mp3"
    assert target.is_file()
    assert target.parent == cfg.paths.music_dir
    # Наружу (в родителя music_dir) ничего не попало.
    assert not (Path(tmp_path) / "escape.mp3").exists()
    assert not (Path(tmp_path) / ".." / "escape.mp3").exists()


# --- POST /api/announce: погода/праздники ---------------------------------


def test_announce_weather_speaks_once(tmp_path, monkeypatch) -> None:
    """kind=weather: текст погоды озвучивается ровно один раз."""
    app = _app(tmp_path)
    controller = app.extensions["radio"]
    spoken = []
    monkeypatch.setattr(controller, "speak", spoken.append)
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg, coordinates=None: "Солнечно, +20")
    monkeypatch.setattr(
        webapp_mod,
        "get_holiday_text",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("не тот источник")),
    )

    response = app.test_client().post("/api/announce", json={"kind": "weather"})

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "text": "Солнечно, +20"}
    assert spoken == ["Солнечно, +20"]


def test_announce_holidays_speaks_once(tmp_path, monkeypatch) -> None:
    """kind=holidays: текст праздников озвучивается ровно один раз."""
    app = _app(tmp_path)
    controller = app.extensions["radio"]
    spoken = []
    monkeypatch.setattr(controller, "speak", spoken.append)
    monkeypatch.setattr(webapp_mod, "get_holiday_text", lambda *a, **k: "Сегодня праздник")
    monkeypatch.setattr(
        webapp_mod,
        "get_weather_text",
        lambda cfg: (_ for _ in ()).throw(AssertionError("не тот источник")),
    )

    response = app.test_client().post("/api/announce", json={"kind": "holidays"})

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "text": "Сегодня праздник"}
    assert spoken == ["Сегодня праздник"]


def test_announce_unknown_kind_does_not_speak(tmp_path, monkeypatch) -> None:
    """Неизвестный kind: 400 и speak не вызывается (источники не трогаем)."""
    app = _app(tmp_path)
    controller = app.extensions["radio"]
    spoken = []
    monkeypatch.setattr(controller, "speak", spoken.append)
    monkeypatch.setattr(
        webapp_mod,
        "get_weather_text",
        lambda cfg: (_ for _ in ()).throw(AssertionError("источник не нужен")),
    )
    monkeypatch.setattr(
        webapp_mod,
        "get_holiday_text",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("источник не нужен")),
    )

    response = app.test_client().post("/api/announce", json={"kind": "news"})

    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    assert spoken == []


# --- GET /api/weather: геоданные и погода ---------------------------------


def _write_geo(path: Path) -> Path:
    """Пишет geo.json в формате geoaddr (свежий timestamp)."""
    data = {
        "ok": True,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "city": "Пенза",
        "coordinates": {"lat": 53.195688, "lon": 45.010768},
        "address": "Россия, Пензенская область, Пенза",
        "accuracy_m": 1058.4,
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _ok_weather(monkeypatch, seen=None):
    """Подменяет сетевой fetch_weather успешным нормализованным ответом."""

    def fetch(config, session=None, coordinates=None):
        if seen is not None:
            seen.append(coordinates)
        return {
            "current": {
                "temperature_2m": 8.0,
                "apparent_temperature": 6.0,
                "wind_speed_10m": 2.0,
                "weather_code": 3,
                "relative_humidity_2m": 70,
            }
        }

    monkeypatch.setattr(weather_mod, "fetch_weather", fetch)


def test_weather_reports_geo_city_coordinates_and_age(tmp_path, monkeypatch) -> None:
    """geo.json + успешная погода: город, координаты, точность и возраст."""
    app, cfg = _app_cfg(tmp_path)
    cfg.geo.out_file = _write_geo(tmp_path / "geo.json")
    seen = []
    _ok_weather(monkeypatch, seen)

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["text"]  # непустая произносимая фраза
    assert "Сейчас на улице" in payload["text"]
    assert payload["city"] == "Пенза"
    assert payload["coordinates"] == {"lat": 53.195688, "lon": 45.010768}
    # Погода запрошена именно по координатам из geo.json.
    assert seen == [(53.195688, 45.010768)]
    assert payload["accuracy_m"] == 1058.4
    # Возраст округляется до целых секунд.
    assert isinstance(payload["age_s"], int)
    assert 0 <= payload["age_s"] < 60


def test_weather_geo_disabled_uses_config_coordinates(tmp_path, monkeypatch) -> None:
    """geo.enabled=false: город не отдаётся, координаты - из конфига."""
    app, cfg = _app_cfg(tmp_path)
    cfg.geo.enabled = False
    cfg.geo.out_file = _write_geo(tmp_path / "geo.json")
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg, coordinates=None: "Ясно, +20")

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["text"] == "Ясно, +20"
    assert payload["coordinates"] == {"lat": 55.75, "lon": 37.62}
    # geo.json игнорируется целиком: его метаданных в ответе нет.
    assert "city" not in payload
    assert "accuracy_m" not in payload
    assert "age_s" not in payload


def test_weather_without_any_coordinates_omits_field(tmp_path, monkeypatch) -> None:
    """Ни geo.json, ни конфига: поле coordinates отсутствует, ответ 200."""
    app, cfg = _app_cfg(tmp_path)
    cfg.geo.out_file = tmp_path / "nope.json"
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg, coordinates=None: "Без данных")

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["text"] == "Без данных"
    assert "coordinates" not in payload
    assert "city" not in payload


@pytest.mark.parametrize("content", ["{не json", ""])
def test_weather_survives_broken_or_empty_geo(
    tmp_path, monkeypatch, content
) -> None:
    """Битый/пустой geo.json: 200, метаданных нет, координаты из конфига."""
    app, cfg = _app_cfg(tmp_path)
    geo_file = tmp_path / "geo.json"
    geo_file.write_text(content, encoding="utf-8")
    cfg.geo.out_file = geo_file
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg, coordinates=None: "Облачно")

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["text"] == "Облачно"
    # read_geo вернул None - город/точность/возраст не добавляются.
    assert "city" not in payload
    assert "accuracy_m" not in payload
    assert "age_s" not in payload
    # Запасной источник координат - weather.latitude/longitude.
    assert payload["coordinates"] == {"lat": 55.75, "lon": 37.62}


def test_weather_empty_geo_object_keeps_fallback_coordinates(
    tmp_path, monkeypatch
) -> None:
    """Пустой объект ``{}``: город не отдаётся, возраст есть, координаты из конфига."""
    app, cfg = _app_cfg(tmp_path)
    cfg.geo.out_file = tmp_path / "geo.json"
    cfg.geo.out_file.write_text("{}", encoding="utf-8")
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg, coordinates=None: "Ветрено")

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["text"] == "Ветрено"
    assert "city" not in payload
    # age_s считается по mtime файла, даже если timestamp не задан.
    assert isinstance(payload["age_s"], int)
    assert payload["coordinates"] == {"lat": 55.75, "lon": 37.62}


def test_weather_provider_failure_returns_200_fallback_text(
    tmp_path, monkeypatch
) -> None:
    """Провайдер недоступен (fetch_weather -> None): 200 и текст-фолбэк."""
    app, cfg = _app_cfg(tmp_path)
    cfg.geo.out_file = tmp_path / "nope.json"
    monkeypatch.setattr(weather_mod, "fetch_weather", lambda *a, **k: None)

    response = app.test_client().get("/api/weather")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["text"] == "Не удалось получить данные о погоде."
    assert "coordinates" not in payload


# --- GET /api/now при упавшем MPD -----------------------------------------


class _ExplodingMPD:
    """MPD, который на любой запрос бросает исключение (соединения нет)."""

    def status(self):
        raise RuntimeError("MPD недоступен")

    def current(self):
        raise RuntimeError("MPD недоступен")


def test_now_survives_broken_mpd_without_traceback(tmp_path, monkeypatch) -> None:
    """Падение MPD: штатный offline-ответ 200, без traceback и мутаций."""
    app = _app(tmp_path)
    controller = app.extensions["radio"]
    controller.mpd = _ExplodingMPD()
    calls = []
    for name in (
        "note_current",
        "flush_pending_deletes",
        "clear_pending",
        "remove_from_queue",
    ):
        if hasattr(controller, name):
            monkeypatch.setattr(
                controller,
                name,
                lambda *a, _name=name, **k: calls.append(_name),
            )

    response = app.test_client().get("/api/now")

    # Текущая политика: GET не отдаёт 5xx, а возвращает offline-состояние.
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["state"] == "stop"
    assert payload["file"] == ""
    assert payload["volume"] == -1
    body = response.get_data(as_text=True)
    assert "Traceback" not in body
    assert "MPD недоступен" not in body
    assert calls == []  # никаких побочных эффектов (история/удаления)


def test_audio_endpoint_reports_volume_chain(tmp_path) -> None:
    """GET /api/audio: ручка (MPD) отдельно от громкости потока в PA."""
    app = _app(tmp_path)
    response = app.test_client().get("/api/audio")
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert isinstance(data["volume"], int)  # -1, если MPD недоступен
    assert "stream_volume" in data  # None, если нет pactl/потока
    assert data["duck_level"] >= 0
    assert "sink" in data
