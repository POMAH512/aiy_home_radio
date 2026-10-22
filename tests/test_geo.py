"""Тесты геоданных: чтение geo.json, запуск geoaddr, приоритет координат."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from radio import geo
from radio.config import Config


def _write_geo(path: Path, **overrides) -> Path:
    """Пишет минимальный geo.json (как geoaddr) с переопределениями."""
    data = {
        "ok": True,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "city": "Пенза",
        "coordinates": {"lat": 53.195688, "lon": 45.010768},
        "address": "Россия, Пензенская область, Пенза",
        "accuracy_m": 1058.4,
    }
    data.update(overrides)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _fake_geoaddr(tmp_path: Path, body: str) -> Path:
    """Скрипт-заглушка geoaddr: получает ``--out``, поведение задаёт ``body``."""
    script = tmp_path / "fake_geoaddr.py"
    script.write_text(
        "import json, sys, time\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n" + body,
        encoding="utf-8",
    )
    return script


# --- read_geo -------------------------------------------------------------


def test_read_geo_valid(tmp_path) -> None:
    """Полный geo.json читается целиком."""
    path = _write_geo(tmp_path / "geo.json")
    info = geo.read_geo(path)
    assert info is not None
    assert info.city == "Пенза"
    assert info.lat == 53.195688
    assert info.lon == 45.010768
    assert info.accuracy_m == 1058.4
    assert info.address == "Россия, Пензенская область, Пенза"
    assert info.has_coordinates is True
    assert info.age_s is not None and info.age_s >= 0


def test_read_geo_missing_file(tmp_path) -> None:
    """Нет файла -> None, без исключения."""
    assert geo.read_geo(tmp_path / "nope.json") is None


def test_read_geo_bad_json(tmp_path) -> None:
    """Битый JSON -> None."""
    path = tmp_path / "geo.json"
    path.write_text("{не json", encoding="utf-8")
    assert geo.read_geo(path) is None


def test_read_geo_not_an_object(tmp_path) -> None:
    """JSON-массив вместо объекта -> None."""
    path = tmp_path / "geo.json"
    path.write_text("[]", encoding="utf-8")
    assert geo.read_geo(path) is None


def test_read_geo_without_coordinates(tmp_path) -> None:
    """Валидный файл без координат: город есть, координат нет."""
    path = _write_geo(
        tmp_path / "geo.json", coordinates=None, latitude=None, longitude=None
    )
    info = geo.read_geo(path)
    assert info is not None
    assert info.city == "Пенза"
    assert info.has_coordinates is False


def test_read_geo_falls_back_to_top_level_coordinates(tmp_path) -> None:
    """Если нет ``coordinates``, берём ``latitude``/``longitude``."""
    path = _write_geo(
        tmp_path / "geo.json",
        coordinates=None,
        latitude=53.1,
        longitude=45.2,
    )
    info = geo.read_geo(path)
    assert info is not None
    assert info.lat == 53.1
    assert info.lon == 45.2


def test_read_geo_age_from_timestamp(tmp_path) -> None:
    """Возраст считается по ``timestamp`` geo.json."""
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 7200))
    path = _write_geo(tmp_path / "geo.json", timestamp=old)
    info = geo.read_geo(path)
    assert info is not None
    assert info.age_s is not None
    assert 7100 <= info.age_s <= 7300


def test_read_geo_age_from_mtime_when_timestamp_bad(tmp_path) -> None:
    """Битый ``timestamp`` -> возраст по времени изменения файла."""
    path = _write_geo(tmp_path / "geo.json", timestamp="вчера")
    info = geo.read_geo(path)
    assert info is not None
    assert info.age_s is not None and info.age_s < 60


def test_read_geo_clamps_negative_age(tmp_path) -> None:
    """Метка времени из будущего не даёт отрицательный возраст."""
    future = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 3600))
    path = _write_geo(tmp_path / "geo.json", timestamp=future)
    info = geo.read_geo(path)
    assert info is not None
    assert info.age_s is not None and info.age_s >= 0


def test_read_city(tmp_path) -> None:
    """read_city отдаёт только город; нет файла -> None."""
    path = _write_geo(tmp_path / "geo.json")
    assert geo.read_city(path) == "Пенза"
    assert geo.read_city(tmp_path / "nope.json") is None


# --- ensure_geo -----------------------------------------------------------


def test_command_args_splits_string() -> None:
    """Строковая команда разбирается shlex; пустая -> []."""
    assert geo._command_args("geoaddr --verbose") == ["geoaddr", "--verbose"]
    assert geo._command_args("   ") == []
    assert geo._command_args(["/usr/bin/geoaddr"]) == ["/usr/bin/geoaddr"]


def test_ensure_geo_success(tmp_path) -> None:
    """Команда пишет geo.json -> данные прочитаны."""
    script = _fake_geoaddr(
        tmp_path,
        "json.dump({'city': 'Пенза', 'coordinates': {'lat': 1.5, 'lon': 2.5}},"
        " open(out, 'w', encoding='utf-8'))\n",
    )
    out = tmp_path / "geo.json"
    info = geo.ensure_geo([sys.executable, str(script)], out, timeout=20)
    assert info is not None
    assert info.city == "Пенза"
    assert info.lat == 1.5
    assert info.lon == 2.5


def test_ensure_geo_nonzero_exit(tmp_path) -> None:
    """Код 2 (геоданные не получены) -> None."""
    script = _fake_geoaddr(tmp_path, "sys.exit(2)\n")
    assert (
        geo.ensure_geo([sys.executable, str(script)], tmp_path / "geo.json", 20)
        is None
    )


def test_ensure_geo_timeout(tmp_path) -> None:
    """Команда не успела -> None."""
    script = _fake_geoaddr(tmp_path, "time.sleep(10)\n")
    started = time.monotonic()
    assert (
        geo.ensure_geo([sys.executable, str(script)], tmp_path / "geo.json", 0.5)
        is None
    )
    assert time.monotonic() - started < 8


def test_ensure_geo_missing_binary(tmp_path) -> None:
    """Несуществующая команда -> None."""
    assert (
        geo.ensure_geo(
            ["definitely-not-a-real-binary-xyz"], tmp_path / "geo.json", 5
        )
        is None
    )


def test_ensure_geo_empty_command(tmp_path) -> None:
    """Пустая команда -> None без запуска."""
    assert geo.ensure_geo("   ", tmp_path / "geo.json", 5) is None


# --- приоритет координат --------------------------------------------------


def _config_with_geo(tmp_path: Path, **overrides) -> Config:
    cfg = Config()
    cfg.geo.out_file = tmp_path / "geo.json"
    for key, value in overrides.items():
        setattr(cfg.geo, key, value)
    return cfg


def test_resolve_coordinates_prefers_geo(tmp_path) -> None:
    """geo.json приоритетнее координат из конфига."""
    cfg = _config_with_geo(tmp_path)
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    _write_geo(tmp_path / "geo.json")
    assert geo.resolve_coordinates(cfg) == (53.195688, 45.010768)


def test_resolve_coordinates_falls_back_to_config(tmp_path) -> None:
    """Нет geo.json -> координаты из конфига."""
    cfg = _config_with_geo(tmp_path)
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    assert geo.resolve_coordinates(cfg) == (55.75, 37.62)


def test_resolve_coordinates_geo_without_coordinates(tmp_path) -> None:
    """Файл без координат не мешает запасному варианту из конфига."""
    cfg = _config_with_geo(tmp_path)
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    _write_geo(tmp_path / "geo.json", coordinates=None)
    assert geo.resolve_coordinates(cfg) == (55.75, 37.62)


def test_resolve_coordinates_disabled_geo(tmp_path) -> None:
    """geo.enabled=false -> только конфиг."""
    cfg = _config_with_geo(tmp_path, enabled=False)
    cfg.weather.latitude = 55.75
    cfg.weather.longitude = 37.62
    _write_geo(tmp_path / "geo.json")
    assert geo.resolve_coordinates(cfg) == (55.75, 37.62)


def test_resolve_coordinates_none(tmp_path) -> None:
    """Ни geo, ни конфиг -> None."""
    cfg = _config_with_geo(tmp_path)
    assert geo.resolve_coordinates(cfg) is None


# --- фоновое обновление ---------------------------------------------------


def test_geo_refresher_retries_until_success(tmp_path) -> None:
    """Первые попытки неудачны — поток повторяет до первого успеха."""
    cfg = _config_with_geo(tmp_path, retry_seconds=0.01)
    calls = []

    def refresh(command, out_file, timeout):
        calls.append(command)
        if len(calls) < 3:
            return None
        return geo.GeoInfo(city="Пенза", lat=1.0, lon=2.0)

    refresher = geo.GeoRefresher(cfg, refresh=refresh)
    refresher.start()
    try:
        deadline = time.monotonic() + 5
        while len(calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        thread = refresher._thread
        assert thread is not None
        thread.join(timeout=5)
        assert len(calls) == 3
        assert not thread.is_alive()
    finally:
        refresher.stop()


def test_geo_refresher_stops_after_success(tmp_path) -> None:
    """После успеха поток больше не запускает команду."""
    cfg = _config_with_geo(tmp_path, retry_seconds=0.01)
    calls = []

    def refresh(command, out_file, timeout):
        calls.append(command)
        return geo.GeoInfo(city="Пенза", lat=1.0, lon=2.0)

    refresher = geo.GeoRefresher(cfg, refresh=refresh)
    refresher.start()
    try:
        thread = refresher._thread
        assert thread is not None
        thread.join(timeout=5)
        assert calls == [cfg.geo.command]
    finally:
        refresher.stop()


def test_geo_refresher_disabled_does_not_start(tmp_path) -> None:
    """geo.enabled=false -> поток не создаётся."""
    cfg = _config_with_geo(tmp_path, enabled=False)
    refresher = geo.GeoRefresher(cfg, refresh=lambda *args: None)
    refresher.start()
    assert refresher._thread is None
    refresher.stop()
