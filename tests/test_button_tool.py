"""Тесты чистого ядра tools/button_test.py: классификация, счётчики и жесты."""

import sys
import wave
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import button_test  # noqa: E402


def test_classify_short_below_threshold():
    assert button_test.classify(0.3, 0.7) == "short"


def test_classify_boundary_is_long():
    # Ровно порог — уже долгое нажатие (как hold_time в gpiozero).
    assert button_test.classify(0.7, 0.7) == "long"


def test_stats_counts_durations_and_long_list():
    stats = button_test.Stats()
    assert stats.add(0.1, 0.7) == "short"
    assert stats.add(2.0, 0.7) == "long"
    assert stats.total == 2
    assert stats.counters() == "за сессию: 2 (коротких 1, долгих 1)"
    assert stats.long_durations == [2.0]
    assert stats.durations == [0.1, 2.0]


def test_summary_empty_and_filled():
    stats = button_test.Stats()
    assert stats.summary() == "нажатий не было"
    stats.add(0.2, 0.7)
    stats.add(0.6, 0.7)
    text = stats.summary()
    assert text.startswith("за сессию: 2 (коротких 2, долгих 0)")
    assert "мин 0.20 с, макс 0.60 с" in text


def test_series_counts_consecutive_presses():
    series = button_test.Series(gap=1.0)
    assert series.add(0.1, 0.7, now=10.0) == ("short", 1, False)
    assert series.add(0.1, 0.7, now=10.5) == ("short", 2, False)
    assert series.add(0.1, 0.7, now=11.0) == ("short", 3, False)


def test_series_resets_after_pause():
    series = button_test.Series(gap=1.0)
    series.add(0.1, 0.7, now=10.0)
    series.add(0.1, 0.7, now=10.4)
    assert series.add(0.1, 0.7, now=12.0) == ("short", 1, True)


def test_series_expire_reports_and_zeroes():
    series = button_test.Series(gap=1.0)
    series.add(0.1, 0.7, now=10.0)
    series.add(0.1, 0.7, now=10.3)
    assert series.expire(10.8) == 0
    assert series.expire(11.5) == 2
    assert series.count == 0


def test_series_long_press_closes_series():
    series = button_test.Series(gap=1.0)
    series.add(0.1, 0.7, now=10.0)
    assert series.add(2.0, 0.7, now=11.0) == ("long", 0, True)
    assert series.count == 0


def test_write_wav_creates_mono_16bit_file(tmp_path):
    path = str(tmp_path / "beep.wav")
    assert button_test.write_wav(path, 0.05) == path
    with wave.open(path, "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == button_test.SOUND_RATE
        assert handle.getnframes() == int(button_test.SOUND_RATE * 0.05)
        assert handle.readframes(10)


def test_parse_mpc_volume():
    assert button_test.parse_mpc_volume("volume:  3%") == 3
    assert button_test.parse_mpc_volume(
        "MAX - SEREBRO\n[playing] #1/3  2:46/4:14 (65%)\nvolume: 42%") == 42
    assert button_test.parse_mpc_volume("") is None
    assert button_test.parse_mpc_volume("[playing] #1/3") is None


def test_beep_volume_is_boosted():
    boost = button_test.BEEP_BOOST
    assert button_test.beep_volume(3) == 3 + boost
    assert button_test.beep_volume(0) == boost
    assert button_test.beep_volume(95) == 100
    assert button_test.beep_volume(120) == 100
    assert button_test.beep_volume(None) is None


def test_parse_mpc_state():
    assert button_test.parse_mpc_state("[playing] #1/3  2:46/4:14 (65%)") == "playing"
    assert button_test.parse_mpc_state("[paused]  #1/3") == "paused"
    assert button_test.parse_mpc_state("[stopped]") == "stopped"
    assert button_test.parse_mpc_state("") is None
    assert button_test.parse_mpc_state("volume: 3%") is None


def test_gesture_action_layout():
    """1 — следующий, 2 — пауза/играть, 3 — +5 (вверх), 4 — −5 (вниз)."""
    assert button_test.gesture_action(1, "playing") == (
        "следующий", "/api/next", None)
    assert button_test.gesture_action(1, "paused") == (
        "следующий", "/api/next", None)
    assert button_test.gesture_action(2, "playing") == ("пауза", "/api/pause", None)
    assert button_test.gesture_action(2, "paused") == ("играть", "/api/play", None)
    assert button_test.gesture_action(2, None) == ("играть", "/api/play", None)
    assert button_test.gesture_action(3, "playing") == (
        "громкость +5", "/api/volume", {"delta": 5})
    assert button_test.gesture_action(4, "playing") == (
        "громкость −5", "/api/volume", {"delta": -5})
    assert button_test.gesture_action(0, "playing") == (None, None, None)
    assert button_test.gesture_action(5, "playing") == (None, None, None)


def test_gesture_path_compatibility():
    assert button_test.gesture_path(1, "playing") == ("следующий", "/api/next")
    assert button_test.gesture_path(3, "playing") == ("громкость +5", "/api/volume")
    assert button_test.gesture_path(5, "playing") == (None, None)
