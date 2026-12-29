"""Тесты загрузки конфигурации: yaml, значения по умолчанию, env RADIO_*."""

from __future__ import annotations

from pathlib import Path

from radio.config import PROJECT_ROOT, Config, WebConfig, load_config


def test_defaults_when_file_missing(tmp_path) -> None:
    """При отсутствии файла берутся значения по умолчанию."""
    cfg = load_config(tmp_path / "нет_такого.yaml")
    assert isinstance(cfg, Config)
    assert cfg.web.port == 8083
    assert cfg.mpd.port == 6600
    assert cfg.weather.configured is False
    assert cfg.source_file is None


def test_web_config_default_port() -> None:
    """Порт веб-интерфейса по умолчанию - 8083."""
    assert WebConfig().port == 8083
    assert WebConfig().host == "0.0.0.0"


def test_load_from_yaml(tmp_path) -> None:
    """Значения читаются из config.yaml."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "mpd:\n"
        "  host: example\n"
        "web:\n"
        "  port: 9000\n"
        "weather:\n"
        "  latitude: 55.0\n"
        "  longitude: 37.0\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.mpd.host == "example"
    assert cfg.web.port == 9000
    assert cfg.weather.configured is True
    assert cfg.weather.latitude == 55.0
    assert cfg.source_file == path


def test_env_overrides_yaml(tmp_path, monkeypatch) -> None:
    """Переменные окружения RADIO_* имеют приоритет над yaml."""
    path = tmp_path / "config.yaml"
    path.write_text("web:\n  port: 9000\n", encoding="utf-8")
    monkeypatch.setenv("RADIO_WEB_PORT", "8123")
    monkeypatch.setenv("RADIO_MPD_HOST", "envhost")
    cfg = load_config(path)
    assert cfg.web.port == 8123
    assert cfg.mpd.host == "envhost"


def test_weather_proxy_from_yaml(tmp_path) -> None:
    """weather.proxy читается из config.yaml и пустая строка = None."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "weather:\n  proxy: http://127.0.0.1:12334\n", encoding="utf-8"
    )
    assert load_config(path).weather.proxy == "http://127.0.0.1:12334"

    empty = tmp_path / "empty.yaml"
    empty.write_text("weather:\n  proxy: ''\n", encoding="utf-8")
    assert load_config(empty).weather.proxy is None


def test_weather_proxy_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_WEATHER_PROXY перекрывает yaml и может отключить прокси."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "weather:\n  proxy: http://127.0.0.1:9999\n", encoding="utf-8"
    )
    monkeypatch.setenv("RADIO_WEATHER_PROXY", "http://127.0.0.1:12334")
    assert load_config(path).weather.proxy == "http://127.0.0.1:12334"

    monkeypatch.setenv("RADIO_WEATHER_PROXY", "")
    assert load_config(path).weather.proxy is None


def test_weather_refresh_command_from_yaml_and_env(tmp_path, monkeypatch) -> None:
    """weather.refresh_command читается из yaml; env перекрывает и отключает."""
    command = "sudo -n systemctl start --no-block vpngw-refresh.service"
    path = tmp_path / "config.yaml"
    path.write_text(
        f"weather:\n  refresh_command: {command}\n", encoding="utf-8"
    )
    assert load_config(path).weather.refresh_command == command

    empty = tmp_path / "empty.yaml"
    empty.write_text("weather:\n  refresh_command: ''\n", encoding="utf-8")
    assert load_config(empty).weather.refresh_command is None

    monkeypatch.setenv("RADIO_WEATHER_REFRESH_COMMAND", "echo refresh")
    assert load_config(path).weather.refresh_command == "echo refresh"

    monkeypatch.setenv("RADIO_WEATHER_REFRESH_COMMAND", "")
    assert load_config(path).weather.refresh_command is None


def test_relative_paths_resolved_to_root(tmp_path) -> None:
    """Относительные пути разрешаются от корня проекта."""
    path = tmp_path / "config.yaml"
    path.write_text("paths:\n  music_dir: mymusic\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.paths.music_dir.is_absolute()
    assert cfg.paths.music_dir.name == "mymusic"


def test_youtubot_defaults(tmp_path) -> None:
    """Значения youtubot по умолчанию (канал и имена файлов контракта)."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.youtubot.channel_dir == "downloads/pi"
    assert cfg.youtubot.known_filename == "known.txt"
    assert cfg.youtubot.request_filename == "request.txt"
    assert cfg.youtubot.playlist_filename == "playlist.txt"
    assert cfg.youtubot.buffer_size == 500
    assert cfg.youtubot.wave_size == 6
    assert cfg.youtubot.pending_seconds == 300.0
    assert cfg.youtubot.wave_stall_seconds == 120.0


def test_youtubot_buffer_size_env_overrides(tmp_path, monkeypatch) -> None:
    """RADIO_YOUTUBOT_BUFFER_SIZE переопределяет размер библиотеки."""
    monkeypatch.setenv("RADIO_YOUTUBOT_BUFFER_SIZE", "120")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.youtubot.buffer_size == 120


def test_boot_defaults(tmp_path) -> None:
    """Приветствие при загрузке включено по умолчанию."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.boot.enabled is True
    assert cfg.boot.jingle == "r2d2.mp3"
    assert cfg.boot.probe is True
    assert cfg.boot.verify is True
    assert cfg.boot.silent is True
    assert cfg.boot.volume is None


def test_boot_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_BOOT_* переопределяют приветствие при загрузке."""
    monkeypatch.setenv("RADIO_BOOT_ENABLED", "false")
    monkeypatch.setenv("RADIO_BOOT_JINGLE", "other.mp3")
    monkeypatch.setenv("RADIO_BOOT_PROBE", "false")
    monkeypatch.setenv("RADIO_BOOT_VERIFY", "false")
    monkeypatch.setenv("RADIO_BOOT_SILENT", "false")
    monkeypatch.setenv("RADIO_BOOT_VOLUME", "70")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.boot.enabled is False
    assert cfg.boot.jingle == "other.mp3"
    assert cfg.boot.probe is False
    assert cfg.boot.verify is False
    assert cfg.boot.silent is False
    assert cfg.boot.volume == 70


def test_audio_volume_fields_defaults(tmp_path) -> None:
    """sink_volume=100 и boot_volume=None по умолчанию (нет двойного затухания)."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.sink_volume == 100
    assert cfg.audio.boot_volume is None


def test_audio_duck_level_defaults_to_floor(tmp_path) -> None:
    """duck_level по умолчанию 10 - «пол», а не 0: утечка не даёт тишину."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.duck_level == 10


def test_audio_duck_level_clamped(tmp_path, monkeypatch) -> None:
    """RADIO_AUDIO_DUCK_LEVEL вне 0..100 зажимается."""
    monkeypatch.setenv("RADIO_AUDIO_DUCK_LEVEL", "250")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.duck_level == 100
    monkeypatch.setenv("RADIO_AUDIO_DUCK_LEVEL", "-5")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.duck_level == 0


def test_audio_volume_fields_env_override(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("RADIO_AUDIO_SINK_VOLUME", "80")
    monkeypatch.setenv("RADIO_AUDIO_BOOT_VOLUME", "55")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.sink_volume == 80
    assert cfg.audio.boot_volume == 55


def test_audio_sink_volume_clamped(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("RADIO_AUDIO_SINK_VOLUME", "250")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.sink_volume == 100


def test_autoplay_defaults(tmp_path) -> None:
    """Живая очередь/автопродление: значения по умолчанию."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.autoplay.enabled is True
    assert cfg.autoplay.list_target == 3
    assert cfg.autoplay.server_refill_at == 1
    assert cfg.autoplay.cooldown_seconds == 180.0
    assert cfg.autoplay.seed_cooldown_seconds == 1800.0
    assert cfg.autoplay.pending_seconds == 300.0
    assert cfg.autoplay.wave_stall_seconds == 120.0
    assert cfg.autoplay.fallback_enabled is True
    assert cfg.autoplay.fallback_station == "europa-plus"
    assert cfg.autoplay.repeat_guard_minutes == 240


def test_autoplay_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_AUTOPLAY_* переопределяют автопродление."""
    monkeypatch.setenv("RADIO_AUTOPLAY_LIST_TARGET", "5")
    monkeypatch.setenv("RADIO_AUTOPLAY_SERVER_REFILL_AT", "2")
    monkeypatch.setenv("RADIO_AUTOPLAY_FALLBACK_ENABLED", "false")
    monkeypatch.setenv("RADIO_AUTOPLAY_FALLBACK_STATION", "retro-fm")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.autoplay.list_target == 5
    assert cfg.autoplay.server_refill_at == 2
    assert cfg.autoplay.fallback_enabled is False
    assert cfg.autoplay.fallback_station == "retro-fm"


def test_autoplay_repeat_guard_env_override(tmp_path, monkeypatch) -> None:
    """``RADIO_AUTOPLAY_REPEAT_GUARD_MINUTES`` задаёт окно антиповтора."""
    monkeypatch.setenv("RADIO_AUTOPLAY_REPEAT_GUARD_MINUTES", "90")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.autoplay.repeat_guard_minutes == 90


def test_audio_playback_defaults(tmp_path) -> None:
    """Robust-проигрыватель и предохранитель включены по умолчанию."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.player == "auto"
    assert cfg.audio.play_timeout == 30.0
    assert cfg.audio.player_volume is None
    assert cfg.audio.announce_headroom == 10


def test_audio_announce_headroom_env_override(tmp_path, monkeypatch) -> None:
    """``RADIO_AUDIO_ANNOUNCE_HEADROOM`` переопределяет запас громкости."""
    monkeypatch.setenv("RADIO_AUDIO_ANNOUNCE_HEADROOM", "20")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.announce_headroom == 20


def test_net_defaults(tmp_path) -> None:
    """Значения сетевых повторов по умолчанию."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.net.attempts == 3
    assert cfg.net.backoff == 1.5
    assert cfg.net.timeout == 15.0


def test_net_and_player_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_NET_* и RADIO_AUDIO_* переопределяют параметры."""
    monkeypatch.setenv("RADIO_NET_ATTEMPTS", "5")
    monkeypatch.setenv("RADIO_NET_TIMEOUT", "20")
    monkeypatch.setenv("RADIO_AUDIO_PLAYER", "paplay")
    monkeypatch.setenv("RADIO_AUDIO_PLAY_TIMEOUT", "12")
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.net.attempts == 5
    assert cfg.net.timeout == 20.0
    assert cfg.audio.player == "paplay"
    assert cfg.audio.play_timeout == 12.0


def test_invalid_top_level_raises(tmp_path) -> None:
    """Неверный корневой тип yaml - ошибка."""
    path = tmp_path / "config.yaml"
    path.write_text("- 1\n- 2\n", encoding="utf-8")
    try:
        load_config(path)
    except ValueError:
        pass
    else:  # pragma: no cover - защита от неверного поведения
        raise AssertionError("ожидался ValueError для не-словаря")


def test_env_path_override(tmp_path, monkeypatch) -> None:
    """RADIO_MUSIC_DIR переопределяет каталог музыки."""
    monkeypatch.setenv("RADIO_MUSIC_DIR", str(tmp_path / "custom_music"))
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.paths.music_dir == Path(tmp_path / "custom_music")


def test_stations_file_default(tmp_path) -> None:
    """Каталог станций по умолчанию - <корень проекта>/data/stations.txt."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.paths.stations_file == PROJECT_ROOT / "data" / "stations.txt"


def test_stations_file_env_override(tmp_path, monkeypatch) -> None:
    """RADIO_STATIONS_FILE переопределяет путь к каталогу станций."""
    monkeypatch.setenv("RADIO_STATIONS_FILE", str(tmp_path / "custom.txt"))
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.paths.stations_file == Path(tmp_path / "custom.txt")

def test_audio_defaults_match_config_example(tmp_path) -> None:
    """Дефолты AudioConfig совпадают с config.example.yaml (устройство voiceHAT)."""
    import yaml

    cfg = load_config(tmp_path / "нет.yaml")
    example_path = PROJECT_ROOT / "config.example.yaml"
    example = yaml.safe_load(example_path.read_text(encoding="utf-8"))["audio"]

    assert example["sample_latency_ms"] == 200
    assert cfg.audio.sample_latency_ms == example["sample_latency_ms"]
    assert example["sink_volume"] == 100
    assert cfg.audio.sink_volume == example["sink_volume"]
    assert example["error_sound"] == "r2d2.mp3"
    assert Path(str(cfg.audio.error_sound)).name == example["error_sound"]
    assert cfg.audio.player == example["player"] == "auto"


def test_audio_lock_defaults(tmp_path) -> None:
    """Межпроцессный замок: путь по умолчанию None, таймаут 30 с."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.audio.lock_path is None
    assert cfg.audio.lock_timeout == 5.0


def test_audio_lock_from_yaml(tmp_path) -> None:
    """``audio.lock_path``/``audio.lock_timeout`` читаются из yaml."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "audio:\n"
        "  lock_path: /tmp/radio-test.lock\n"
        "  lock_timeout: 2.5\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.audio.lock_path == "/tmp/radio-test.lock"
    assert cfg.audio.lock_timeout == 2.5


def test_audio_lock_timeout_validated(tmp_path) -> None:
    """Отрицательный/мусорный таймаут замка заменяется дефолтом."""
    path = tmp_path / "config.yaml"
    path.write_text("audio:\n  lock_timeout: -5\n", encoding="utf-8")
    assert load_config(path).audio.lock_timeout == 5.0

    path.write_text("audio:\n  lock_timeout: мусор\n", encoding="utf-8")
    assert load_config(path).audio.lock_timeout == 5.0


def test_autoplay_intervals_defaults(tmp_path) -> None:
    """Периоды независимых циклов: сеть 30 с, расписание 10 с, amp/consume 30 с."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.autoplay.poll_interval == 30.0
    assert cfg.autoplay.schedule_interval == 10.0
    assert cfg.autoplay.amp_interval == 30.0
    assert cfg.autoplay.consume_interval == 30.0


def test_autoplay_intervals_from_yaml_and_env(tmp_path, monkeypatch) -> None:
    """Периоды циклов читаются из yaml, env важнее, значения < 1 с - к 1 с."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "autoplay:\n"
        "  schedule_interval: 5.0\n"
        "  amp_interval: 0.2\n"
        "  consume_interval: 15.0\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.autoplay.schedule_interval == 5.0
    assert cfg.autoplay.amp_interval == 1.0  # валидация снизу
    assert cfg.autoplay.consume_interval == 15.0

    monkeypatch.setenv("RADIO_AUTOPLAY_SCHEDULE_INTERVAL", "2.5")
    monkeypatch.setenv("RADIO_AUTOPLAY_AMP_INTERVAL", "45")
    cfg = load_config(path)
    assert cfg.autoplay.schedule_interval == 2.5
    assert cfg.autoplay.amp_interval == 45.0


def test_geo_defaults(tmp_path) -> None:
    """Дефолты геоданных: свои провайдеры в процессе, кэш geo.json."""
    cfg = load_config(tmp_path / "нет.yaml")
    assert cfg.geo.enabled is True
    # На Windows этот путь не существует - сверяем хвост, а не корень.
    assert str(cfg.geo.out_file).replace("\\", "/").endswith("home/pi/geo.json")
    assert cfg.geo.timeout == 12.0
    assert cfg.geo.retry_seconds == 60.0
    assert cfg.geo.greeting_refresh_timeout == 25.0


def test_geo_from_yaml(tmp_path) -> None:
    """Секция geo читается из yaml; относительный путь - от корня проекта."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "geo:\n"
        "  enabled: false\n"
        "  out_file: geo.json\n"
        "  timeout: 12\n"
        "  retry_seconds: 5\n"
        "  greeting_refresh_timeout: 8\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.geo.enabled is False
    assert cfg.geo.out_file == PROJECT_ROOT / "geo.json"
    assert cfg.geo.timeout == 12.0
    assert cfg.geo.retry_seconds == 5.0
    assert cfg.geo.greeting_refresh_timeout == 8.0


def test_geo_env_overrides(tmp_path, monkeypatch) -> None:
    """Переменные RADIO_GEO_* сильнее yaml."""
    path = tmp_path / "config.yaml"
    path.write_text("geo:\n  enabled: false\n", encoding="utf-8")
    monkeypatch.setenv("RADIO_GEO_ENABLED", "true")
    monkeypatch.setenv("RADIO_GEO_OUT_FILE", str(tmp_path / "env_geo.json"))
    monkeypatch.setenv("RADIO_GEO_TIMEOUT", "30")
    monkeypatch.setenv("RADIO_GEO_RETRY_SECONDS", "7")
    cfg = load_config(path)
    assert cfg.geo.enabled is True
    assert cfg.geo.out_file == tmp_path / "env_geo.json"
    assert cfg.geo.timeout == 30.0
    assert cfg.geo.retry_seconds == 7.0

