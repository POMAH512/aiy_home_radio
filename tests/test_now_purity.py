"""GET состояния не меняет состояние.

``/api/now`` — чистый запрос: историю прослушиваний и отложенные удаления
обслуживает серверный такт (``WaveSyncWorker`` → ``poll_track_change``), а не
браузер. Раньше GET писал историю и планировал удаление файлов, причём без
замка при ``threaded=True``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

from flask import Flask

from radio import webapp as webapp_mod
from radio.config import Config


class _FakeMPD:
    """Минимальный MPD: играет локальный трек, очередь непустая."""

    def status(self) -> Dict[str, Any]:
        return {"state": "play", "song": 0, "volume": 50}

    def current(self) -> Dict[str, Any]:
        return {"file": "a.ogg", "Title": "A"}

    def queue(self) -> List[Dict[str, Any]]:
        return [
            {"file": "a.ogg", "pos": 0},
            {"file": "b.ogg", "pos": 1},
        ]


class _SpyController:
    """Контроллер-шпион: фиксирует любые вызовы, меняющие состояние."""

    def __init__(self) -> None:
        self.mpd = _FakeMPD()
        self.source = "playlist"
        self.calls: List[str] = []

    def note_current(self, current: Dict[str, Any]) -> None:
        self.calls.append("note_current")

    def flush_pending_deletes(self) -> None:
        self.calls.append("flush_pending_deletes")


def _app(controller: Any) -> Flask:
    """Приложение с зарегистрированными системными маршрутами (без сети/воркера)."""
    app = Flask(__name__)
    app.extensions["autoplay"] = SimpleNamespace(note_manual_source=lambda: None)
    webapp_mod._register_api_system(app, controller, Config())
    return app


def test_get_now_does_not_touch_history_or_deletions(tmp_path) -> None:
    """GET /api/now только читает: шпионы мутаций не вызваны."""
    controller = _SpyController()
    client = _app(controller).test_client()

    response = client.get("/api/now")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["file"] == "a.ogg"
    assert payload["title"] == "A"
    assert controller.calls == []
