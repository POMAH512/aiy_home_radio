"""Снимок таблицы маршрутов Flask-приложения.

Защищает от случайного изменения URL, методов и имён endpoint'ов (от них
зависят ``url_for`` в шаблонах). Приложение собирается так же, как в
``tests/test_orders_api.py``.
"""

from __future__ import annotations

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


def _app(tmp_path: Path):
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
    return webapp_mod.create_app(cfg)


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
