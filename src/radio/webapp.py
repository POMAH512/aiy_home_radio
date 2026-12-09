"""Flask-приложение интернет-радио: веб-интерфейс и REST API.

Запуск::

    PYTHONPATH=src python -m radio.webapp

Приложение слушает ``config.web.host:config.web.port`` (по умолчанию
``0.0.0.0:8083``).

API:

    GET  /                 → страница приложения
    GET  /api/now          → что играет сейчас + состояние
    GET  /api/stations     → каталог станций
    GET  /api/orders       → «Мой плейлист» (живая очередь MPD) + флаг волны
    POST /api/play         → продолжить воспроизведение / играть трек заказов
    POST /api/play/station/<id> → включить радиостанцию
    POST /api/pause        → пауза (user_paused)
    POST /api/stop         → стоп (user_paused)
    POST /api/next         → следующий трек/станция
    POST /api/volume       → установить громкость
    POST /api/order        → отправить заказ (смена волны) на внешний сервер
    POST /api/orders/remove → убрать треки из «Моего плейлиста»
    POST /api/announce     → озвучить погоду/праздники (кнопки в плеере)
    GET  /api/weather      → текст погоды
    GET  /api/holidays     → текст праздников
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import RequestEntityTooLarge

from . import logsetup
from . import stations as station_catalog
from .autoplay import Autoplay, set_user_paused
from .config import Config, load_config
from .control import SOURCE_PLAYLIST, SOURCE_RADIO, RadioController
from .geo import GeoRefresher, active_geo
from .holidays import get_holiday_text
from .mpdctl import MPDBusyError
from .order import (
    _wave_incoming,
    enqueue_pending_order,
    load_pending_orders,
    place_order_now,
    wave_payload,
)
from .playlist import MAX_UPLOAD_BYTES, PlaylistError
from .wave import WaveState
from .wave_worker import WaveSyncWorker
from .weather import get_weather_text
from .yt_fetcher import YtFetcher

log = logging.getLogger(__name__)

#: Сколько секунд ждать освобождения MPD-замка на управляющих запросах
#: (next/pause/play). Дольше - отвечаем «занято», чтобы запрос не «висел».
CONTROL_LOCK_TIMEOUT = 2.0

#: Префиксы потоковых (радио) записей очереди.
_STREAM_PREFIXES = ("http://", "https://")

#: Аудио-расширения, которые срезаем при показе названия.
_AUDIO_EXT = (".mp3", ".ogg", ".oga", ".opus", ".wav", ".flac", ".m4a", ".aac")


def _asset_version(app: Flask) -> str:
    """Короткий хеш статики для сброса кэша браузера (``?v=...``)."""
    digest = hashlib.sha256()
    static_folder = Path(app.static_folder or "")
    for name in ("app.css", "app.js"):
        try:
            digest.update((static_folder / name).read_bytes())
        except OSError:
            digest.update(name.encode("utf-8"))
    return digest.hexdigest()[:8]


def create_app(config: Optional[Config] = None) -> Flask:
    """Создаёт и настраивает Flask-приложение."""
    cfg = config or load_config()
    cfg.paths.ensure_dirs()
    # Каталог станций читаем ДО создания контроллера: RadioController берёт
    # первую станцию из уже загруженного списка. Сбой/отсутствие файла не
    # критичны - станции останутся встроенными (см. stations.load).
    station_catalog.load(cfg.paths.stations_file)

    app = Flask(__name__)
    #: Жёсткий предел тела запроса: Flask отвергает более крупное тело ДО
    #: чтения (413), не отдавая его в память процесса.
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    controller = RadioController(cfg)
    wave_state = WaveState(cfg.paths.data_dir / "wave_state.json")
    autoplay = Autoplay(cfg, wave_state, controller)
    sync_worker = WaveSyncWorker(cfg, wave_state, controller, autoplay=autoplay)
    app.extensions["radio_config"] = cfg
    app.extensions["radio"] = controller
    app.extensions["playlist_wave"] = wave_state
    app.extensions["playlist_sync"] = sync_worker
    app.extensions["autoplay"] = autoplay
    app.extensions["asset_version"] = _asset_version(app)
    # Долгоживущий фоновый поток: добор очереди + автопродление каждые poll_interval.
    sync_worker.start()
    # Владелец потока: Flask не даёт штатного shutdown-hook - гасим при выходе.
    atexit.register(sync_worker.stop)

    _register_pages(app, controller, cfg)
    _register_api(app, controller, cfg, wave_state, autoplay)
    return app


def _ok(**payload: Any) -> Any:
    """Стандартный успешный JSON-ответ."""
    body: Dict[str, Any] = {"ok": True}
    body.update(payload)
    return jsonify(body)


def _error(message: str, status: int = 400) -> Tuple[Any, int]:
    """Стандартный ответ об ошибке."""
    return jsonify({"ok": False, "error": message}), status


# --- утилиты представления ------------------------------------------------


def _to_int(value: Any, default: int = 0) -> int:
    """Приводит значение к int с безопасным значением по умолчанию."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _basename(path: Any) -> str:
    """Имя файла без каталогов (для путей MPD и абсолютных)."""
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1]


def _display_title(value: Any, fallback: str = "") -> str:
    """Название для показа: без аудио-расширения."""
    text = str(value or fallback or "").strip()
    if not text:
        return ""
    suffix = Path(text).suffix.lower()
    if suffix in _AUDIO_EXT:
        return text[: -len(suffix)]
    return text


def _secs(value: Any) -> int:
    """Длительность из MPD-поля (``time`` может быть ``"3:45"`` или ``"225.3"``)."""
    if value is None:
        return 0
    if isinstance(value, str):
        if ":" in value:
            total = 0
            for part in value.split(":"):
                total = total * 60 + _to_int(part, 0)
            return total
        if "." in value:
            try:
                return int(float(value))
            except ValueError:
                return 0
    return _to_int(value, 0)


def _tag(song: Dict[str, Any], *keys: str) -> str:
    """Первое непустое значение тега MPD (регистр ключа у MPD различается)."""
    for key in keys:
        value = song.get(key)
        if value:
            return str(value)
    return ""


def _is_stream(file: Any) -> bool:
    """Потоковая (радио) ли запись очереди."""
    return str(file or "").startswith(_STREAM_PREFIXES)


def _local_entries(controller: RadioController) -> List[Dict[str, Any]]:
    """Локальные (непотоковые) записи очереди MPD в порядке проигрывания."""
    return [
        entry
        for entry in controller.mpd.queue()
        if str(entry.get("file") or "") and not _is_stream(entry.get("file"))
    ]


def _current_playback_file(controller: RadioController) -> str:
    """Файл текущего локального трека, если плеер в play/pause (иначе ``""``)."""
    try:
        state = str(controller.mpd.status().get("state", ""))
        if state not in ("play", "pause"):
            return ""
        current = controller.mpd.current() or {}
    except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
        log.debug("Не удалось прочитать текущий трек: %s", exc)
        return ""
    file = str(current.get("file") or "")
    if not file or _is_stream(file):
        return ""
    return file


def _requested_file(
    controller: RadioController, payload: Dict[str, Any]
) -> str:
    """Файл, который просит включить тап по строке (``id``, иначе ``index``)."""
    ident = payload.get("id")
    if ident is not None and str(ident):
        return str(ident)
    if payload.get("index") is None:
        return ""
    entries = _local_entries(controller)
    if not entries:
        return ""
    index = max(0, min(_to_int(payload.get("index"), 0), len(entries) - 1))
    return str(entries[index].get("file") or "")


def _is_current_track_request(
    controller: RadioController, payload: Dict[str, Any]
) -> bool:
    """Запрошен ли в ``payload`` уже играющий (или стоящий на паузе) трек."""
    try:
        wanted = _requested_file(controller, payload)
        if not wanted:
            return False
        current = _current_playback_file(controller)
        if not current:
            return False
        if wanted == current:
            return True
        base = _basename(wanted)
        return bool(base) and base == _basename(current)
    except Exception as exc:  # noqa: BLE001 - не мешаем обычному пути
        log.debug("Не удалось определить текущий трек: %s", exc)
        return False


def _order_play_pos(
    entries: List[Dict[str, Any]], payload: Dict[str, Any]
) -> Optional[int]:
    """Позиция записи очереди для тапа по «Моему плейлисту».

    Приоритет - точный ``id`` (путь/имя файла из строки списка): тап не зависит
    от позиционного индекса и от хвоста волны. Если ``id`` не задан/не найден -
    откат к ``index`` (совместимость со старым клиентом). ``None`` - трек не найден.
    """
    ident = payload.get("id")
    if ident is not None and str(ident):
        wanted = str(ident)
        base = _basename(wanted)
        for entry in entries:
            if str(entry.get("file") or "") == wanted:
                return entry.get("pos")
        for entry in entries:
            if _basename(entry.get("file")) == base:
                return entry.get("pos")
        return None
    if not entries:
        return None
    index = max(0, min(_to_int(payload.get("index"), 0), len(entries) - 1))
    return entries[index].get("pos")


def _offline_now() -> Dict[str, Any]:
    """Ответ ``/api/now``, когда MPD недоступен или ничего не играет."""
    return {
        "state": "stop",
        "volume": -1,
        "source": None,
        "station_id": None,
        "file": "",
        "title": "",
        "subtitle": "",
        "cover": None,
        "has_next": False,
        "has_prev": False,
    }


def _now_payload(controller: RadioController) -> Dict[str, Any]:
    """Сводный «сейчас играет» в форме, ожидаемой клиентом.

    Только чтение: историю и удаления обслуживает серверный такт
    (``WaveSyncWorker`` → ``controller.poll_track_change()``), поэтому GET не
    меняет состояние и не требует замка при ``threaded=True``.
    """
    try:
        status = controller.mpd.status()
        current = controller.mpd.current() or {}
    except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
        log.warning("Не удалось получить состояние: %s", exc)
        return _offline_now()

    file = str(current.get("file") or "")
    state = status.get("state", "stop")
    volume = _to_int(status.get("volume"), -1)
    song_pos = _to_int(status.get("song"), -1)

    # Радио (поток): вперёд/назад листают каталог станций по кругу.
    if file and _is_stream(file):
        station = station_catalog.by_url(file)
        nav = bool(station_catalog.STATIONS)
        return {
            "state": state,
            "volume": volume,
            "source": "radio",
            "station_id": station.id if station else None,
            "file": "",
            "title": station.name if station else "Радио",
            "subtitle": station_catalog.GENRE_NAMES.get(station.genre, "") if station else "",
            "cover": None,
            "has_next": nav,
            "has_prev": nav,
        }

    # Локальный трек: навигация по локальным записям очереди.
    if file:
        positions = [
            entry["pos"]
            for entry in _local_entries(controller)
            if entry.get("pos") is not None
        ]
        title = _tag(current, "Title", "title") or _basename(file)
        return {
            "state": state,
            "volume": volume,
            "source": "song",
            "station_id": None,
            "file": file,
            "title": _display_title(title, _basename(file)),
            "subtitle": _tag(current, "Artist", "artist"),
            "cover": None,
            "has_next": any(pos > song_pos for pos in positions),
            # «Назад» есть только в кольцевом буфере из 2+ локальных записей:
            # при единственной песне перематывать некуда (кнопка неактивна).
            "has_prev": len(positions) >= 2,
        }

    offline = _offline_now()
    offline["state"] = state
    offline["volume"] = volume
    return offline


def _queue_tracks(controller: RadioController) -> List[Dict[str, Any]]:
    """Треки живой очереди MPD для API (``[{name, playing}]``)."""
    return [
        {"name": entry["name"], "playing": entry["playing"]}
        for entry in controller.playlist_queue()
    ]


def _kick_wave_sync(app: Flask) -> None:
    """Мягко просит фоновый воркер докачать волну (сбой запуска не критичен)."""
    worker = app.extensions.get("playlist_sync")
    if worker is None:
        return
    try:
        worker.kick()
    except Exception as exc:  # noqa: BLE001 - запуск потока не должен ломать запрос
        log.warning("Не удалось запустить фоновую докачку волны: %s", exc)


def _set_user_paused(cfg: Config, paused: bool) -> None:
    """Запоминает ручной стоп/паузу (автопродление не спорит с человеком)."""
    try:
        set_user_paused(cfg.paths.data_dir, paused)
    except Exception as exc:  # noqa: BLE001 - флаг не критичен
        log.debug("Не удалось сохранить user_paused: %s", exc)


def _register_pages(app: Flask, controller: RadioController, cfg: Config) -> None:
    """HTML-страницы интерфейса."""

    @app.get("/")
    def index() -> str:
        version = app.extensions.get("asset_version", "")
        return render_template("index.html", asset_css=version, asset_js=version)


def _register_api(
    app: Flask,
    controller: RadioController,
    cfg: Config,
    wave_state: WaveState,
    autoplay: Autoplay,
) -> None:
    """REST API: тонкий диспетчер по группам маршрутов."""
    _register_api_system(app, controller, cfg)
    _register_api_playback(app, controller)
    _register_api_orders(app, controller, cfg)
    _register_api_media(app, controller, cfg, wave_state, autoplay)
    _register_api_errors(app)


def _register_api_system(
    app: Flask, controller: RadioController, cfg: Config
) -> None:
    """Состояние плеера, каталог станций, источник и объявления."""
    # autoplay уже создан в create_app до регистрации маршрутов - берём тот же объект.
    autoplay = app.extensions["autoplay"]

    # --- состояние --------------------------------------------------------

    @app.get("/api/boot")
    def api_boot() -> Any:
        """Отчёт инициализации при загрузке (data/logs/init_report.json).

        Только чтение: файл пишет ``radio.init``. Если отчёта нет -
        ``{"ok": true, "report": null}``.
        """
        path = Path(cfg.paths.log_dir) / "init_report.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _ok(report=None)
        return _ok(report=report)

    @app.get("/api/now")
    def api_now() -> Any:
        return jsonify(_now_payload(controller))

    @app.get("/api/status")
    def api_status() -> Any:
        try:
            return _ok(status=controller.status())
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.warning("Не удалось получить статус: %s", exc)
            return _ok(status={"source": controller.source, "state": "unknown"})

    @app.get("/api/stations")
    def api_stations() -> Any:
        return _ok(
            stations=[
                {"id": s.id, "name": s.name, "url": s.url, "genre": s.genre}
                for s in station_catalog.STATIONS
            ]
        )

    # --- станции ----------------------------------------------------------

    @app.post("/api/play/station/<station_id>")
    def api_play_station(station_id: str) -> Any:
        if station_catalog.by_id(station_id) is None:
            return _error("Станция не найдена", 404)
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.play_station(station_id)
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        autoplay.note_manual_source()
        return _ok(status=controller.status())

    # --- источник и объявления --------------------------------------------

    @app.post("/api/source")
    def api_source() -> Any:
        payload = request.get_json(silent=True) or {}
        source = payload.get("source")
        if source is None:
            controller.toggle_source()
        elif source == SOURCE_RADIO:
            controller.play_station()
        elif source == SOURCE_PLAYLIST:
            controller.play_playlist()
        else:
            return _error("Неизвестный источник")
        # Ручной выбор источника: fallback не должен возвращать список сам.
        autoplay.note_manual_source()
        _set_user_paused(cfg, False)
        return _ok(status=controller.status())

    # --- объявления -------------------------------------------------------

    @app.get("/api/weather")
    def api_weather() -> Any:
        # geo.json читаем ОДИН раз: и для города, и для координат.
        geo = active_geo(cfg)
        payload: Dict[str, Any] = {}
        coordinates = None
        if geo is not None:
            if geo.city:
                payload["city"] = geo.city
            if geo.accuracy_m is not None:
                payload["accuracy_m"] = geo.accuracy_m
            if geo.age_s is not None:
                payload["age_s"] = round(geo.age_s)
            if geo.lat is not None and geo.lon is not None:
                coordinates = (geo.lat, geo.lon)
                payload["source"] = "geo"
        if coordinates is None:
            weather_cfg = getattr(cfg, "weather", None)
            if (
                weather_cfg is not None
                and weather_cfg.latitude is not None
                and weather_cfg.longitude is not None
            ):
                coordinates = (weather_cfg.latitude, weather_cfg.longitude)
                payload["source"] = "config"
        payload["text"] = get_weather_text(cfg, coordinates=coordinates)
        if coordinates is not None:
            payload["coordinates"] = {"lat": coordinates[0], "lon": coordinates[1]}
        return _ok(**payload)

    @app.get("/api/audio")
    def api_audio() -> Any:
        """Диагностика цепочки громкости.

        Ручка одна - громкость MPD (её пишут кнопка и ``POST /api/volume``).
        ``stream_volume`` - громкость потока MPD в PulseAudio: её владелец -
        ducking (временно, на время объявления) плюс ремонт 0→100. Если
        ``volume`` > 0, а ``stream_volume`` == 0 - музыка играет «в тишину»;
        именно этот случай дал баг 22.10.2026 (f3de414).

        Отдельный эндпоинт, а не поле в ``/api/status``: ``pactl`` - это
        subprocess, в опросе статуса он лишний.
        """
        try:
            status = controller.status() or {}
        except Exception:  # noqa: BLE001 - диагностика не должна падать
            status = {}
        volume = _to_int(status.get("volume"), -1)
        stream_volume: Any = None
        tts = getattr(controller, "tts", None)
        if tts is not None:
            try:
                index = tts.find_sink_input()
                if index is not None:
                    stream_volume = tts.get_sink_input_volume(index)
            except Exception:  # noqa: BLE001 - нет pactl/потока - это ответ
                stream_volume = None
        return _ok(
            volume=volume,
            stream_volume=stream_volume,
            duck_level=int(getattr(cfg.audio, "duck_level", 10)),
            sink=str(getattr(cfg.audio, "sink", "")),
        )

    @app.get("/api/holidays")
    def api_holidays() -> Any:
        return _ok(
            text=get_holiday_text(cfg.paths.holiday_file, cfg.paths.birthday_file)
        )

    @app.post("/api/announce")
    def api_announce() -> Any:
        payload = request.get_json(silent=True) or {}
        kind = str(payload.get("kind", "")).strip().lower()
        if kind == "weather":
            text = get_weather_text(cfg)
        elif kind == "holidays":
            text = get_holiday_text(cfg.paths.holiday_file, cfg.paths.birthday_file)
        else:
            return _error("Неизвестный тип объявления")
        controller.speak(text)
        return _ok(text=text)


def _register_api_playback(
    app: Flask, controller: RadioController
) -> None:
    """Воспроизведение: play/pause/stop/next/prev/volume."""
    # cfg нужен для флага user_paused - берём тот же объект, что и create_app.
    cfg = app.extensions["radio_config"]

    # --- воспроизведение --------------------------------------------------

    @app.post("/api/play")
    def api_play() -> Any:
        payload = request.get_json(silent=True) or {}
        source = payload.get("source")

        if source == "orders":
            # Тап по УЖЕ играющему треку - полный no-op: не трогаем MPD и не
            # запускаем перестановку/удаление (иначе трек считается покинутым).
            if _is_current_track_request(controller, payload):
                return _ok()
            # Тап по треку «Моего плейлиста»: он встаёт в начало списка и играет.
            try:
                with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                    controller.purge_streams()
                    entries = _local_entries(controller)
                    if not entries:
                        return _error("Список пуст")
                    pos = _order_play_pos(entries, payload)
                    if pos is None:
                        return _error("Трек не найден")
                    if pos != 0:
                        controller.mpd.move(pos, 0)
                    controller.mpd.play_pos(0)
                    controller.begin_playlist()
            except MPDBusyError:
                return _error("MPD занят, повторите", 503)
            except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
                log.warning("Не удалось включить трек заказов: %s", exc)
                return _error(str(exc), 502)
            _set_user_paused(cfg, False)
            return _ok()

        # Без источника - продолжить воспроизведение.
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.mpd.play()
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        _set_user_paused(cfg, False)
        return _ok()

    @app.post("/api/pause")
    def api_pause() -> Any:
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.mpd.pause()
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        _set_user_paused(cfg, True)
        return _ok()

    @app.post("/api/stop")
    def api_stop() -> Any:
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.mpd.stop()
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        _set_user_paused(cfg, True)
        return _ok()

    @app.post("/api/next")
    def api_next() -> Any:
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.next()
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        return _ok()

    @app.post("/api/prev")
    def api_prev() -> Any:
        try:
            with controller.mpd.locked(timeout=CONTROL_LOCK_TIMEOUT):
                controller.prev()
        except MPDBusyError:
            return _error("MPD занят, повторите", 503)
        return _ok()

    @app.post("/api/volume")
    def api_volume() -> Any:
        payload = request.get_json(silent=True) or {}
        try:
            if "delta" in payload:
                volume = controller.volume_step(int(payload["delta"]))
            elif "volume" in payload:
                volume = controller.set_volume(int(payload["volume"]))
            else:
                volume = controller.set_volume(int(payload.get("value", 0)))
        except (TypeError, ValueError):
            return _error("Некорректная громкость")
        return _ok(volume=volume)


def _register_api_orders(
    app: Flask, controller: RadioController, cfg: Config
) -> None:
    """«Мой плейлист»: живая очередь, заказ и удаление треков."""
    # wave_state уже создан в create_app - берём тот же объект из расширений.
    wave_state = app.extensions["playlist_wave"]

    # --- «Мой плейлист» (заказы) ------------------------------------------

    @app.get("/api/orders")
    def api_orders() -> Any:
        """Живая очередь MPD + хвост волны + флаг загрузки."""
        try:
            entries = _local_entries(controller)
            current_name = controller.current_file_name()
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.warning("Не удалось прочитать очередь: %s", exc)
            return _ok(items=[], pending=False, error=str(exc))

        # Последний локальный трек в буфере не убираем (иначе - тишина).
        only_local = len(entries) <= 1
        items: List[Dict[str, Any]] = []
        for entry in entries:
            file = str(entry.get("file") or "")
            name = _basename(file)
            # Текущий определяется по файлу (currentsong), а не по индексу ``song``:
            # на паузе/стопе он часто ``-1``, и «играющий» ошибочно считался съёмным.
            is_current = bool(current_name) and name == current_name
            title = _tag(entry, "title", "Title") or name
            items.append(
                {
                    "id": file,
                    "title": _display_title(title, name),
                    "subtitle": _tag(entry, "artist", "Artist"),
                    "duration": _secs(entry.get("time", entry.get("Time"))),
                    "removable": (not is_current) and (not only_local),
                }
            )

        # «Хвост» списка: названия волны, ещё не ставшие локальными треками.
        # Исключаем «зомби»: треки, уже стоящие в живой очереди MPD.
        queue_names = [str(entry.get("file") or "") for entry in entries]
        for index, item in enumerate(
            wave_payload(cfg, wave_state, queue_names=queue_names)
        ):
            items.append(
                {
                    "id": f"wave:{index}",
                    "title": item["title"],
                    "subtitle": "",
                    "duration": 0,
                    "state": "wave",
                    "source": item["source"],
                    "removable": False,
                }
            )

        return _ok(
            items=items,
            pending=wave_state.is_pending(),
            deferred=len(load_pending_orders(cfg.paths.data_dir)),
        )

    @app.post("/api/order")
    def api_order() -> Any:
        payload = request.get_json(silent=True) or {}
        query = str(payload.get("query", "")).strip()
        if not query:
            return _error("Пустой запрос")

        # Пока волна грузится (pending или висит request.txt), заказ НЕ отправляем
        # сразу: clear_pending() подрезал бы живую очередь, а запись request.txt
        # потерялась бы (сервер снесёт её вместе с текущей волной). Вместо 409
        # ПРИНИМАЕМ заказ и откладываем - воркер отправит его, когда канал
        # освободится (flush_pending_orders).
        fetcher = YtFetcher(cfg.youtubot, cfg.net)
        try:
            if _wave_incoming(wave_state, fetcher, cfg):
                pending_len = enqueue_pending_order(cfg, query)
                return (
                    _ok(
                        deferred=True,
                        queued=[],
                        message="Заказ принят - отправим после загрузки волны",
                        pending=pending_len,
                    ),
                    202,
                )

            # Ядро заказа вынесено в order.place_order_now (его же зовёт воркер
            # при отправке отложенного заказа).
            try:
                queued = place_order_now(cfg, controller, wave_state, fetcher, query)
            except ValueError as exc:
                return _error(str(exc))
            except Exception as exc:  # noqa: BLE001 - сеть/сервер могут отказать
                log.warning("Не удалось отправить заказ: %s", exc)
                return _error("Не удалось отправить заказ на сервер", 502)
        finally:
            fetcher.close()
        # Запускаем фоновую докачку волны, не дожидаясь следующего опроса клиента.
        _kick_wave_sync(app)
        return _ok(queued=queued)

    @app.post("/api/orders/remove")
    def api_orders_remove() -> Any:
        payload = request.get_json(silent=True) or {}
        raw = payload.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return _error("Не выбраны треки")

        requested = [str(name) for name in raw]
        plan = controller.removal_plan(requested)
        removed = 0
        try:
            with controller.mpd.locked():
                # С конца - чтобы удаление не сдвигало ещё не обработанные позиции.
                for pos in sorted(plan["positions"], reverse=True):
                    controller.mpd.delete_pos(pos)
                    removed += 1
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.warning("Не удалось убрать треки: %s", exc)
            return _error(str(exc), 502)

        if removed == 0:
            if plan["current_hit"]:
                message = "Играет сейчас - убрать нельзя"
            elif plan["kept"]:
                message = "Нельзя убрать последний трек буфера"
            else:
                message = "Нечего убирать"
            return _error(message)
        return _ok(removed=removed, kept=plan["kept"], blocked=plan["blocked"])


def _register_api_media(
    app: Flask,
    controller: RadioController,
    cfg: Config,
    wave_state: WaveState,
    autoplay: Autoplay,
) -> None:
    """Волна и файлы: playlist, sync, upload, delete, play_track."""

    # --- совместимость (загрузка файлов и такт волны) ---------------------

    @app.get("/api/playlist")
    def api_playlist() -> Any:
        tracks = _queue_tracks(controller)
        try:
            queue_names = [
                str(entry.get("file") or "") for entry in _local_entries(controller)
            ]
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось прочитать очередь для хвоста: %s", exc)
            queue_names = []
        return _ok(
            tracks=tracks,
            count=len(tracks),
            wave=wave_payload(cfg, wave_state, queue_names=queue_names),
            pending=wave_state.is_pending(),
        )

    @app.post("/api/playlist/sync")
    def api_playlist_sync() -> Any:
        """Не блокирует: просит фоновый воркер докачать волну и сразу отдаёт статус."""
        _kick_wave_sync(app)
        snapshot = app.extensions["playlist_sync"].snapshot()
        try:
            tracks = _queue_tracks(controller)
        except Exception as exc:  # noqa: BLE001 - MPD может быть недоступен
            log.debug("Не удалось прочитать очередь для sync: %s", exc)
            tracks = []
        return _ok(
            running=bool(snapshot.get("running")),
            added=list(snapshot.get("added") or []),
            pending=bool(snapshot.get("pending")),
            tracks=tracks,
        )

    @app.post("/api/playlist")
    def api_upload() -> Any:
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return _error("Файл не передан")
        try:
            # Потоковая запись: файл не читается в память целиком.
            target = controller.playlist.add_stream(
                uploaded.filename, uploaded.stream
            )
        except PlaylistError as exc:
            return _error(str(exc))
        return _ok(name=target.name)

    @app.delete("/api/playlist/<path:name>")
    def api_delete(name: str) -> Any:
        # Убираем ИЗ ОЧЕРЕДИ; файл в кэше (library) остаётся.
        if not controller.remove_from_queue(name):
            return _error("Трек не в очереди", 404)
        return _ok()

    @app.post("/api/playlist/<path:name>/play")
    def api_play_track(name: str) -> Any:
        try:
            controller.play_playlist(name)
        except PlaylistError as exc:
            return _error(str(exc), 404)
        return _ok(status=controller.status())


def _register_api_errors(app: Flask) -> None:
    """404: JSON для ``/api/``, HTML-страница - для остальных путей."""

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_error_obj) -> Any:
        """Превышен ``MAX_CONTENT_LENGTH``: JSON 413 вместо обрыва соединения."""
        return _error(
            f"Файл слишком большой (предел {MAX_UPLOAD_BYTES} байт)", 413
        )

    @app.errorhandler(404)
    def not_found(_error_obj) -> Any:
        if request.path.startswith("/api/"):
            return _error("Не найдено", 404)
        version = app.extensions.get("asset_version", "")
        return render_template("index.html", asset_css=version, asset_js=version), 404


def main() -> None:
    """Точка входа для запуска как ``python -m radio.webapp``."""
    cfg = load_config()
    logsetup.setup_logging(cfg, "webapp")
    app = create_app(cfg)
    # Геоданные: одна попытка при старте, затем повторы до первого успеха.
    # Поток живёт в radio-web, потому что radio-init - oneshot и уже завершён.
    geo_refresher = GeoRefresher(cfg)
    geo_refresher.start()
    atexit.register(geo_refresher.stop)
    log.info("Веб-интерфейс: http://%s:%s/", cfg.web.host, cfg.web.port)
    app.run(host=cfg.web.host, port=cfg.web.port, debug=cfg.web.debug, threaded=True)


if __name__ == "__main__":
    main()
