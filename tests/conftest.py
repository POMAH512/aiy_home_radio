"""Общая настройка тестов.

Добавляет каталог ``src`` в ``sys.path``, чтобы тесты запускались и без
переменной окружения ``PYTHONPATH=src``. Также изолирует межпроцессный замок
аудио: без этого тесты, создающие ``RadioController`` с дефолтным конфигом,
писали бы файл в ``/run/radio`` или ``data/audio.lock``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture(autouse=True)
def _isolate_audio_lock(tmp_path, monkeypatch):
    """Каждый тест получает свой путь файлового замка объявлений."""
    monkeypatch.setenv("RADIO_AUDIO_LOCK", str(tmp_path / "audio.lock"))
