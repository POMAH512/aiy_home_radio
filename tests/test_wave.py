"""Тесты волны и флага «грузится волна» (wave_store + WaveState)."""

from __future__ import annotations

from radio import wave_store
from radio.wave import WaveState


# --- wave_store (dict helpers) -------------------------------------------

def test_wave_read_empty() -> None:
    """Пустой словарь читается как «нет волны»."""
    assert wave_store.wave_read({}) == ("", [], 0, None)


def test_wave_set_new_resets_cursor_and_stall() -> None:
    """Новая подпись сбрасывает курсор и stall."""
    data: dict = {}
    assert wave_store.wave_set(data, "s1", ["a", "b"]) is True
    wave_store.wave_advance(data, 2)
    wave_store.wave_stall(data, 123.0)
    assert wave_store.wave_read(data)[2:] == (2, 123.0)

    assert wave_store.wave_set(data, "s2", ["c", "d"]) is True
    sig, titles, cursor, stall = wave_store.wave_read(data)
    assert (sig, titles, cursor, stall) == ("s2", ["c", "d"], 0, None)


def test_wave_set_same_sig_ignored() -> None:
    """Тот же манифест не сбрасывает курсор."""
    data = {"sig": "s1", "titles": ["a"], "cursor": 1}
    assert wave_store.wave_set(data, "s1", ["a"]) is False
    assert data["cursor"] == 1


def test_wave_set_empty_titles_ignored() -> None:
    """Пустой манифест не стирает текущую волну."""
    data = {"sig": "s1", "titles": ["a"], "cursor": 0}
    assert wave_store.wave_set(data, "s2", []) is False
    assert wave_store.wave_read(data)[1] == ["a"]


def test_wave_advance_bounded() -> None:
    """Курсор не выходит за границы списка."""
    data = {"titles": ["a", "b"], "cursor": 0}
    wave_store.wave_advance(data, 5)
    assert data["cursor"] == 2


def test_pending_ttl(monkeypatch) -> None:
    """Флаг снимается по TTL."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(wave_store.time, "time", lambda: clock["t"])
    data: dict = {}
    wave_store.pending_set(data, True, ttl=10.0)
    assert wave_store.pending_get(data) is True
    clock["t"] += 11
    assert wave_store.pending_get(data) is False
    wave_store.pending_set(data, False)
    assert wave_store.pending_get(data) is False


# --- WaveState (file-backed) ---------------------------------------------

def test_wave_state_roundtrip(tmp_path) -> None:
    """Файловое состояние: волна, курсор, stall, новая волна."""
    state = WaveState(tmp_path / "wave_state.json")
    assert state.read() == ("", [], 0, None)

    assert state.set_wave("sig1", ["a", "b"]) is True
    state.advance(1)
    assert state.remaining() == ["b"]

    state.set_stall(42.0)
    assert state.read()[3] == 42.0

    assert state.set_wave("sig2", ["c"]) is True
    _sig, titles, cursor, stall = state.read()
    assert titles == ["c"] and cursor == 0 and stall is None
    assert state.remaining() == ["c"]


def test_wave_state_persists_across_instances(tmp_path) -> None:
    """Состояние переживает новый экземпляр (данные на диске)."""
    path = tmp_path / "wave_state.json"
    first = WaveState(path)
    first.set_wave("sig", ["x", "y"])
    first.advance(2)

    second = WaveState(path)
    assert second.read()[1] == ["x", "y"]
    assert second.remaining() == []


def test_wave_state_pending_ttl(tmp_path, monkeypatch) -> None:
    """Флаг загрузки в файле снимается по TTL."""
    clock = {"t": 0.0}
    monkeypatch.setattr(wave_store.time, "time", lambda: clock["t"])
    state = WaveState(tmp_path / "wave_state.json")
    assert state.is_pending() is False
    state.set_pending(True, ttl=5.0)
    assert state.is_pending() is True
    clock["t"] += 6
    assert state.is_pending() is False
