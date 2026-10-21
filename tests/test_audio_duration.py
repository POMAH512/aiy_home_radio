"""Кэш длительности: ffprobe не должен зваться на каждый сэмпл."""

from __future__ import annotations

from pathlib import Path

from radio import tts
from radio.audio.duration import DurationCache


class _Probe:
    """Счётчик вызовов «дорогого» пробника."""

    def __init__(self, value=1.5):
        self.calls = []
        self.value = value

    def __call__(self, path):
        self.calls.append(str(path))
        return self.value


def _touch(path: Path, size: int = 10) -> Path:
    path.write_bytes(b"\0" * size)
    return path


def test_second_call_does_not_probe(tmp_path) -> None:
    probe = _Probe()
    cache = DurationCache(probe)
    path = _touch(tmp_path / "a.mp3")

    assert cache.duration(path) == 1.5
    assert cache.duration(path) == 1.5

    assert len(probe.calls) == 1


def test_changed_file_is_probed_again(tmp_path) -> None:
    probe = _Probe()
    cache = DurationCache(probe)
    path = _touch(tmp_path / "a.mp3", size=10)
    cache.duration(path)

    _touch(path, size=20)  # размер изменился → другой ключ
    cache.duration(path)

    assert len(probe.calls) == 2


def test_none_is_cached_too(tmp_path) -> None:
    """Недоступная длительность кэшируется: не дёргаем ffprobe повторно."""
    probe = _Probe(value=None)
    cache = DurationCache(probe)
    path = _touch(tmp_path / "a.mp3")

    assert cache.duration(path) is None
    assert cache.duration(path) is None

    assert len(probe.calls) == 1


def test_missing_file_probes_without_cache(tmp_path) -> None:
    probe = _Probe(value=None)
    cache = DurationCache(probe)
    missing = tmp_path / "nope.mp3"

    assert cache.duration(missing) is None
    cache.duration(missing)

    assert len(probe.calls) == 2  # нечего кэшировать — ключа нет


def test_capacity_evicts_oldest(tmp_path) -> None:
    probe = _Probe()
    cache = DurationCache(probe, capacity=2)
    paths = [_touch(tmp_path / ("%d.mp3" % i)) for i in range(3)]

    for path in paths:
        cache.duration(path)
    cache.duration(paths[0])  # первый вытеснен → новый пробник

    assert len(probe.calls) == 4


def test_clear_forgets_everything(tmp_path) -> None:
    probe = _Probe()
    cache = DurationCache(probe)
    path = _touch(tmp_path / "a.mp3")
    cache.duration(path)
    cache.clear()
    cache.duration(path)

    assert len(probe.calls) == 2


def test_playback_timeout_uses_cache(tmp_path, monkeypatch) -> None:
    """``playback_timeout`` берёт длительность из кэша, а не из ffprobe."""
    calls = []

    def fake_probe(path):
        calls.append(str(path))
        return 2.0

    monkeypatch.setattr(tts, "_ffprobe_duration", fake_probe)
    tts._DURATION_CACHE.clear()
    path = _touch(tmp_path / "a.mp3")

    first = tts.playback_timeout(path)
    second = tts.playback_timeout(path)

    assert first == second
    assert len(calls) == 1
