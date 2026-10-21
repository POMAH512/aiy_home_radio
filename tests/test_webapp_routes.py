"""Маршруты Flask-приложения: снимок url_map и сценарии API.

Снимок защищает от случайного изменения URL, методов и имён endpoint'ов (от них
зависят ``url_for`` в шаблонах). Сценарные тесты идут через Flask test client:
загрузка файла, объявления и ``/api/now`` при упавшем MPD. Настоящий MPD и сеть
не поднимаются: приложение собирается с временными каталогами.
"""

from __future__ import annotations

import io
from pathlib import Path

from radio import webapp as webapp_mod
from radio.config import Config, PathsConfig

#: Ожидаемая таблица маршрутов: ``"METHODS путь endpoint"``, отсортированная.
#: ``static`` исключён: его правила задаёт сам Flask.
EXPECTED_ROUTES = [
    "DELETE,OPTIONS /api/playlist/<path:name> api_delete",
    "GET,HEAD,OPTIONS / index",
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
    monkeypatch.setattr(webapp_mod, "get_weather_text", lambda cfg: "Солнечно, +20")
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
