"""Тесты геоданных: кэш ``geo.json``, провайдеры IP, приветствие, CLI."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from radio import geo
from radio.config import Config


def _write_geo(path: Path, **overrides) -> Path:
    """Пишет geo.json (как geoaddr/refresh_geo) с переопределениями."""
    data = {
        "ok": True,
        "version": "2.0",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "public_ip": "203.0.113.7",
        "city": "Пенза",
        "coordinates": {"lat": 53.195688, "lon": 45.010768},
        "accuracy_m": 1058.4,
    }
    data.update(overrides)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _provider(name="ipwho.is", weight=1.0, lat=53.19, lon=45.01, city="Пенза", ok=True):
    return {
        "name": name,
        "weight": weight,
        "ok": ok,
        "city": city,
        "lat": lat,
        "lon": lon,
        "error": None if ok else "нет данных",
    }


# --- read_geo -------------------------------------------------------------


def test_read_geo_valid(tmp_path) -> None:
    """Файл geo.json читается целиком."""
    path = _write_geo(tmp_path / "geo.json")
    info = geo.read_geo(path)
    assert info is not None
    assert info.city == "Пенза"
    assert info.lat == 53.195688
    assert info.lon == 45.010768
    assert info.accuracy_m == 1058.4
    assert info.public_ip == "203.0.113.7"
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
    """Возраст читается по ``timestamp`` geo.json."""
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 7200))
    path = _write_geo(tmp_path / "geo.json", timestamp=old)
    info = geo.read_geo(path)
    assert info is not None
    assert info.age_s is not None
    assert 7100 <= info.age_s <= 7300


def test_read_geo_age_from_mtime_when_timestamp_bad(tmp_path) -> None:
    """Битый ``timestamp`` -> возраст по времени изменения файла."""
    path = _write_geo(tmp_path / "geo.json", timestamp="что-то")
    info = geo.read_geo(path)
    assert info is not None
    assert info.age_s is not None and info.age_s < 60


def test_read_geo_clamps_negative_age(tmp_path) -> None:
    """Часы ушли назад - возраст не отрицательный."""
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


def test_write_geo_is_atomic_and_creates_parents(tmp_path) -> None:
    """write_geo создаёт каталог, не оставляет .tmp и пишет валидный JSON."""
    target = tmp_path / "nested" / "geo.json"
    geo.write_geo(target, {"ok": True, "city": "Москва"})
    assert json.loads(target.read_text(encoding="utf-8"))["city"] == "Москва"
    assert not (target.with_name(target.name + ".tmp")).exists()


# --- парсеры провайдеров --------------------------------------------------


def test_parse_ipwhois_ok() -> None:
    """ipwho.is: координаты и город из корня ответа."""
    fields = geo.parse_ipwhois(
        {
            "success": True,
            "ip": "203.0.113.7",
            "city": "Пенза",
            "region": "Пензенская область",
            "country": "Russia",
            "country_code": "RU",
            "latitude": 53.19,
            "longitude": 45.01,
            "connection": {"isp": "Ростелеком", "org": "RT"},
        }
    )
    assert fields["city"] == "Пенза"
    assert fields["lat"] == 53.19
    assert fields["lon"] == 45.01
    assert fields["isp"] == "Ростелеком"


def test_parse_ipwhois_error_raises() -> None:
    """ipwho.is: ``success=false`` -> ValueError (провайдер считается упавшим)."""
    with pytest.raises(ValueError):
        geo.parse_ipwhois({"success": False, "message": "reserved range"})


def test_parse_ipapi_ok_and_error() -> None:
    """ip-api.com: ``status=success`` и ошибка иначе."""
    fields = geo.parse_ipapi(
        {
            "status": "success",
            "query": "203.0.113.7",
            "city": "Пенза",
            "regionName": "Пензенская область",
            "country": "Russia",
            "countryCode": "RU",
            "lat": 53.19,
            "lon": 45.01,
        }
    )
    assert fields["lat"] == 53.19 and fields["city"] == "Пенза"
    with pytest.raises(ValueError):
        geo.parse_ipapi({"status": "fail", "message": "private range"})


def test_parse_ipinfo_loc_string() -> None:
    """ipinfo.io: координаты строкой ``loc`` = "lat,lon"."""
    fields = geo.parse_ipinfo(
        {"ip": "203.0.113.7", "city": "Пенза", "loc": "53.19,45.01"}
    )
    assert fields["lat"] == 53.19
    assert fields["lon"] == 45.01


def test_parse_ipinfo_without_loc() -> None:
    """ipinfo.io без ``loc``: город есть, координат нет."""
    fields = geo.parse_ipinfo({"city": "Пенза"})
    assert fields["lat"] is None and fields["lon"] is None


# --- кластеризация и точность --------------------------------------------


def test_haversine_known_distance() -> None:
    """1° широты ≈ 111.2 км."""
    distance = geo.haversine_m(0.0, 0.0, 1.0, 0.0)
    assert 111_000 <= distance <= 111_500


def test_build_clusters_merges_close_points() -> None:
    """Точки в пределах 400 м - один кластер, центр между ними."""
    clusters = geo.build_clusters(
        [
            _provider("a", 1.0, 53.1900, 45.0100),
            _provider("b", 1.0, 53.1905, 45.0105),
        ]
    )
    assert len(clusters) == 1
    assert clusters[0]["count"] == 2
    assert clusters[0]["weight"] == pytest.approx(2.0)


def test_build_clusters_keeps_far_points_apart() -> None:
    """Точки в разных городах - разные кластеры, первый тяжелее."""
    clusters = geo.build_clusters(
        [
            _provider("a", 1.0, 53.19, 45.01),
            _provider("b", 1.0, 55.75, 37.62),
            _provider("c", 0.4, 55.7503, 37.6204),
        ]
    )
    assert len(clusters) == 2
    assert clusters[0]["members"] == ["b", "c"]


def test_build_clusters_ignores_failed_providers() -> None:
    """Упавшие провайдеры в кластеризацию не попадают."""
    clusters = geo.build_clusters([_provider(ok=False), _provider("b")])
    assert len(clusters) == 1
    assert clusters[0]["members"] == ["b"]


def test_accuracy_stats_radius_and_spread() -> None:
    """Радиус покрывает 75 % веса, spread - максимальное расхождение."""
    clusters = geo.build_clusters(
        [
            _provider("a", 1.0, 53.19, 45.01),
            _provider("b", 0.2, 53.30, 45.10),
        ]
    )
    accuracy, spread = geo.accuracy_stats(clusters, clusters[0])
    assert accuracy == pytest.approx(0.0, abs=1.0)  # 1.0/1.2 уже ≥ 75 %
    assert spread > 1000


def test_resolve_city_takes_nearest_provider() -> None:
    """Город - у провайдера, чья точка ближе к центру кластера."""
    providers = [
        _provider("far", 1.0, 55.0, 37.0, "Москва"),
        _provider("near", 0.5, 53.19, 45.01, "Пенза"),
    ]
    primary = {"lat": 53.19, "lon": 45.01}
    assert geo.resolve_city(providers, primary) == "Пенза"


def test_resolve_city_none_without_candidates() -> None:
    """Нет городов у провайдеров -> None."""
    assert geo.resolve_city([_provider(city=None)], {"lat": 1.0, "lon": 2.0}) is None


# --- координаты ----------------------------------------------------------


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
    """Файл есть, координат нет -> конфиг."""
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


# --- определение IP и обновление кэша ------------------------------------


def test_detect_public_ip_uses_first_valid(monkeypatch) -> None:
    """Первый валидный IP из источников; два одинаковых - без предупреждения."""
    answers = {geo.IP_SOURCES[0]: "203.0.113.7", geo.IP_SOURCES[1]: "203.0.113.7"}

    def fake_get(url, timeout, want_json=True, retries=1):
        return answers.get(url), None

    monkeypatch.setattr(geo, "http_get", fake_get)
    assert geo.detect_public_ip(1.0) == "203.0.113.7"


def test_detect_public_ip_none_without_network(monkeypatch) -> None:
    """Все источники молчат -> None (приветствие без города, без падения)."""
    monkeypatch.setattr(geo, "http_get", lambda *a, **k: (None, OSError("нет сети")))
    assert geo.detect_public_ip(0.1) is None


def test_refresh_geo_writes_contract(tmp_path, monkeypatch) -> None:
    """refresh_geo пишет контракт geo.json (город, координаты, IP, точность)."""
    cfg = _config_with_geo(tmp_path)
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "203.0.113.7")
    monkeypatch.setattr(
        geo,
        "query_providers",
        lambda ip, timeout: [
            _provider("ipwho.is", 1.0, 53.19, 45.01, "Пенза"),
            _provider("ip-api.com", 1.0, 53.1904, 45.0104, "Пенза"),
        ],
    )
    info = geo.refresh_geo(cfg)
    assert info is not None
    assert info.city == "Пенза"
    assert info.public_ip == "203.0.113.7"
    payload = json.loads(cfg.geo.out_file.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["public_ip"] == "203.0.113.7"
    assert payload["coordinates"]["lat"] == pytest.approx(53.19, abs=0.01)
    assert "accuracy_m" in payload and "timestamp" in payload
    assert payload["providers"][0]["name"] == "ipwho.is"


def test_refresh_geo_no_providers_keeps_cache(tmp_path, monkeypatch) -> None:
    """Ни один провайдер не ответил -> None, старый кэш не трогаем."""
    cfg = _config_with_geo(tmp_path)
    _write_geo(cfg.geo.out_file, city="Старый")
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "203.0.113.7")
    monkeypatch.setattr(geo, "query_providers", lambda ip, timeout: [_provider(ok=False)])
    assert geo.refresh_geo(cfg) is None
    assert geo.read_city(cfg.geo.out_file) == "Старый"


def test_refresh_geo_disabled(tmp_path) -> None:
    """geo.enabled=false -> ничего не делает."""
    cfg = _config_with_geo(tmp_path, enabled=False)
    assert geo.refresh_geo(cfg) is None


# --- приветствие ---------------------------------------------------------


def test_city_for_greeting_without_cache(tmp_path) -> None:
    """Нет кэша -> None (приветствие без города)."""
    assert geo.city_for_greeting(_config_with_geo(tmp_path)) is None


def test_city_for_greeting_same_ip_uses_cache(tmp_path, monkeypatch) -> None:
    """IP тот же -> кэшированный город, даже если файл старый (ночь без сети)."""
    cfg = _config_with_geo(tmp_path)
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 86400 * 3))
    _write_geo(cfg.geo.out_file, timestamp=old, public_ip="203.0.113.7")

    def forbidden(*args, **kwargs):
        raise AssertionError("при совпадении IP обновлять гео нельзя")

    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "203.0.113.7")
    monkeypatch.setattr(geo, "refresh_geo", forbidden)
    assert geo.city_for_greeting(cfg) == "Пенза"


def test_city_for_greeting_unknown_ip_uses_cache(tmp_path, monkeypatch) -> None:
    """Сеть недоступна (IP не определён) -> город из кэша."""
    cfg = _config_with_geo(tmp_path)
    _write_geo(cfg.geo.out_file, public_ip="203.0.113.7")
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: None)
    assert geo.city_for_greeting(cfg) == "Пенза"


def test_city_for_greeting_ip_changed_refreshes(tmp_path, monkeypatch) -> None:
    """IP сменился -> гео обновляется ДО приветствия, город свежий."""
    cfg = _config_with_geo(tmp_path)
    _write_geo(cfg.geo.out_file, public_ip="203.0.113.7")
    calls = {}

    def fake_refresh(config, timeout=None, public_ip=None):
        calls["ip"] = public_ip
        return geo.GeoInfo(city="Москва", lat=55.75, lon=37.62, public_ip=public_ip)

    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "198.51.100.9")
    monkeypatch.setattr(geo, "refresh_geo", fake_refresh)
    assert geo.city_for_greeting(cfg) == "Москва"
    assert calls["ip"] == "198.51.100.9"


def test_city_for_greeting_ip_changed_but_refresh_failed(tmp_path, monkeypatch) -> None:
    """IP сменился, обновление не вышло -> None (не называем старый город)."""
    cfg = _config_with_geo(tmp_path)
    _write_geo(cfg.geo.out_file, public_ip="203.0.113.7")
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "198.51.100.9")
    monkeypatch.setattr(geo, "refresh_geo", lambda *a, **k: None)
    assert geo.city_for_greeting(cfg) is None


def test_city_for_greeting_disabled(tmp_path) -> None:
    """geo.enabled=false -> None."""
    assert geo.city_for_greeting(_config_with_geo(tmp_path, enabled=False)) is None


# --- фоновое обновление --------------------------------------------------


def test_geo_refresher_retries_until_success(tmp_path) -> None:
    """Одна попытка не удалась - поток повторяет до первого успеха."""
    cfg = _config_with_geo(tmp_path, retry_seconds=0.01)
    calls = []

    def refresh(config):
        calls.append(config)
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
    """После успеха поток больше не запускает обновление."""
    cfg = _config_with_geo(tmp_path, retry_seconds=0.01)
    calls = []

    def refresh(config):
        calls.append(config)
        return geo.GeoInfo(city="Пенза", lat=1.0, lon=2.0)

    refresher = geo.GeoRefresher(cfg, refresh=refresh)
    refresher.start()
    try:
        thread = refresher._thread
        assert thread is not None
        thread.join(timeout=5)
        assert calls == [cfg]
    finally:
        refresher.stop()


def test_geo_refresher_disabled_does_not_start(tmp_path) -> None:
    """geo.enabled=false -> поток не создаётся."""
    cfg = _config_with_geo(tmp_path, enabled=False)
    refresher = geo.GeoRefresher(cfg, refresh=lambda *args: None)
    refresher.start()
    assert refresher._thread is None
    refresher.stop()


# --- CLI -----------------------------------------------------------------


def test_cli_ip_mode(monkeypatch, capsys) -> None:
    """``--ip`` печатает только публичный IP, код 0."""
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: "203.0.113.7")
    assert geo.main(["--ip"]) == 0
    assert capsys.readouterr().out.strip() == "203.0.113.7"


def test_cli_ip_mode_without_network(monkeypatch) -> None:
    """``--ip`` без сети -> код 2."""
    monkeypatch.setattr(geo, "detect_public_ip", lambda timeout: None)
    assert geo.main(["--ip"]) == 2


def test_cli_refresh_writes_out(tmp_path, monkeypatch, capsys) -> None:
    """CLI обновляет кэш в ``--out`` и печатает город; код 0."""
    out = tmp_path / "geo.json"

    def fake_refresh(cfg, timeout=None, public_ip=None):
        geo.write_geo(
            cfg.geo.out_file,
            {
                "ok": True,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "city": "Пенза",
                "coordinates": {"lat": 53.19, "lon": 45.01},
                "public_ip": "203.0.113.7",
                "accuracy_m": 900.0,
            },
        )
        return geo.read_geo(cfg.geo.out_file)

    monkeypatch.setattr(geo, "refresh_geo", fake_refresh)
    assert geo.main(["--out", str(out), "--json"]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["city"] == "Пенза"
    assert "Пенза" in capsys.readouterr().out

def test_resolve_city_prefers_russian_name_near_primary() -> None:
    """Города в пределах 2 км: выигрывает ip-api.com (русское имя)."""
    providers = [
        _provider("ipwho.is", 1.0, 53.1957, 45.0108, "Penza"),
        _provider("ip-api.com", 1.0, 53.2040, 45.0200, "Пенза"),
    ]
    primary = {"lat": 53.1957, "lon": 45.0108}
    assert geo.resolve_city(providers, primary) == "Пенза"


def test_resolve_city_ignores_far_provider_name() -> None:
    """Далеко стоящий провайдер не диктует город, даже если он приоритетный."""
    providers = [
        _provider("ipwho.is", 1.0, 53.1957, 45.0108, "Пенза"),
        _provider("ip-api.com", 1.0, 55.7500, 37.6200, "Москва"),
    ]
    primary = {"lat": 53.1957, "lon": 45.0108}
    assert geo.resolve_city(providers, primary) == "Пенза"
