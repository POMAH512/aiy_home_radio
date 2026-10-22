"""Тесты HIL-смоука: парсеры и решение «тишина» без живого устройства."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "hil_smoke.py"
spec = importlib.util.spec_from_file_location("hil_smoke", TOOL)
assert spec is not None and spec.loader is not None
hil = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hil)


MPC_PLAYING = (
    "XELYN - DJ Дождик — Почему же (Xelyn Remix)\n"
    "[playing] #1/3   0:45/4:39 (16%)\n"
    "volume: 40%   repeat: off   random: off   single: off   consume: on\n"
)
SINKS = (
    "Sink #0\n"
    "\tState: RUNNING\n"
    "\tName: alsa_output.platform-soc_sound.stereo-fallback\n"
    "\tMute: no\n"
    "\tVolume: front-left: 65536 / 100% / 0.00 dB,   "
    "front-right: 65536 / 100% / 0.00 dB\n"
)
STREAM_SILENT = (
    "Sink Input #99\n"
    "\tVolume: front-left: 0 /   0% / -inf dB,   front-right: 0 /   0% / -inf dB\n"
    "\tCorked: no\n"
    '\tapplication.name = "Music Player Daemon"\n'
)
STREAM_OK = STREAM_SILENT.replace("0 /   0%", "65536 / 100%")
AMP_ON = "GPIO 16: level=1 fsel=1 func=OUTPUT\n"


def _runner(stream: str):
    """Фейковый runner: отдаёт канонические ответы подсистем."""

    def run(args, timeout=10.0, env=None):
        name = Path(str(args[0])).name
        argv = [str(item) for item in args]
        if name == "systemctl":
            return 0, "active\nactive\nactive\nactive\n", ""
        if name == "mpc":
            return 0, MPC_PLAYING, ""
        if name == "pactl" and argv[1:3] == ["list", "sinks"]:
            return 0, SINKS, ""
        if name == "pactl" and argv[1:3] == ["list", "sink-inputs"]:
            return 0, stream, ""
        if name == "raspi-gpio":
            return 0, AMP_ON, ""
        return 127, "", "нет такого бинарника"

    return run


def _prepare(tmp_path, monkeypatch):
    geo = tmp_path / "geo.json"
    geo.write_text(
        json.dumps(
            {
                "ok": True,
                "timestamp": hil.time.strftime("%Y-%m-%dT%H:%M:%S"),
                "city": "Пенза",
                "coordinates": {"lat": 53.19, "lon": 45.01},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hil, "GEO_FILE", geo)
    # HTTP-проверку в этом тесте не гоняем: она ходит на живой порт.
    monkeypatch.setattr(
        hil, "check_api", lambda timeout=10.0: hil._check("api_weather", True, "stub")
    )


def test_parse_mpd_stream_reads_index_and_volume() -> None:
    """Индекс потока и громкость берутся из блока ``Sink Input``."""
    parsed = hil.parse_mpd_stream(STREAM_OK)
    assert parsed == {"index": 99, "volume": 100}


def test_parse_mpd_stream_none_when_music_not_playing() -> None:
    """Пустой список sink-inputs — потока MPD нет."""
    assert hil.parse_mpd_stream("") is None


def test_parse_mpc_status() -> None:
    """Состояние, громкость и трек из ``mpc status``."""
    status = hil.parse_mpc_status(MPC_PLAYING)
    assert status["state"] == "playing"
    assert status["volume"] == 40
    assert "Дождик" in status["song"]


def test_collect_flags_stream_at_zero(tmp_path, monkeypatch) -> None:
    """Главная регрессия: поток 0% при mpc 40% — отчёт не ok."""
    _prepare(tmp_path, monkeypatch)
    report = hil.collect(_runner(STREAM_SILENT))
    assert report["ok"] is False
    stream = next(item for item in report["checks"] if item["name"] == "stream")
    assert stream["ok"] is False
    assert "тишину" in stream["detail"]
    assert report["summary"]["failed"] >= 1


def test_collect_ok_when_chain_healthy(tmp_path, monkeypatch) -> None:
    """Здоровое устройство: все проверки ok."""
    _prepare(tmp_path, monkeypatch)
    report = hil.collect(_runner(STREAM_OK))
    assert report["ok"] is True, report["checks"]
    assert report["summary"]["failed"] == 0
    assert report["summary"]["total"] == 7


def test_collect_reports_missing_amp(tmp_path, monkeypatch) -> None:
    """Усилитель выключен — проверка amp падает, остальное не мешает."""
    _prepare(tmp_path, monkeypatch)

    def run(args, timeout=10.0, env=None):
        if Path(str(args[0])).name == "raspi-gpio":
            return 0, "GPIO 16: level=0 fsel=1 func=OUTPUT\n", ""
        return _runner(STREAM_OK)(args, timeout, env)

    report = hil.collect(run)
    amp = next(item for item in report["checks"] if item["name"] == "amp")
    assert amp["ok"] is False and "level=0" in amp["detail"]
