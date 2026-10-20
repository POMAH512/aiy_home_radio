#!/usr/bin/env python3
"""Проба звука: как реально звучит файл поверх MPD.

Для каждого файла (и для каждого режима проигрывания) запускает запись
монитора sink через ``parec``, проигрывает файл и по записи считает:
потерю старта (onset), слышимую длительность (потерю хвоста), пик и RMS.

Режимы:
  plain  — ``paplay <файл>`` (без фильтров, «сырой» путь в PA)
  simple — ``ffmpeg -i <файл> -f pulse default`` (без -af)
  prod   — ровно прод-команда ``radio.tts.build_play_command``

Запуск на Pi:
  PYTHONPATH=/home/pi/radio/src RADIO_CONFIG=/home/pi/radio/config.yaml \
  /home/pi/radio/.venv/bin/python tools/voice_probe.py --dir data/sounds
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

RATE = 48000
CHANNELS = 2
SILENCE_THRESHOLD = 300  # амплитуда s16 (~-40 dBFS)
MIN_RUN = 400  # ~8 мс подряд выше порога


def sh(cmd: List[str], timeout: Optional[float] = None) -> Tuple[int, bytes]:
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout


def probe_file(path: Path) -> dict:
    rc, out = sh([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration,bit_rate:stream=channels,sample_rate,codec_name",
        "-of", "json", str(path),
    ])
    try:
        data = json.loads(out.decode("utf-8", "replace") or "{}")
    except Exception:
        data = {}
    fmt = data.get("format") or {}
    stream = (data.get("streams") or [{}])[0]
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        duration = None
    return {
        "duration": duration,
        "bit_rate": fmt.get("bit_rate"),
        "channels": stream.get("channels"),
        "sample_rate": stream.get("sample_rate"),
        "codec": stream.get("codec_name"),
    }


class Capture:
    """Запись монитора sink в raw s16le через parec."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.proc: Optional[subprocess.Popen] = None
        self.started = 0.0

    def start(self) -> None:
        sink = os.environ.get("PROBE_SINK") or "@DEFAULT_MONITOR@"
        self.proc = subprocess.Popen(
            [
                "parec", "--device=" + sink, "--format=s16le",
                "--rate=%d" % RATE, "--channels=%d" % CHANNELS,
                "--raw",
            ],
            stdout=open(self.path, "wb"),
            stderr=subprocess.DEVNULL,
        )
        self.started = time.monotonic()
        time.sleep(0.25)

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self.proc = None


def _analysis(raw: bytes) -> dict:
    count = len(raw) // 2
    if count <= 0:
        return {"peak_db": None, "rms_db": None, "onset_ms": None,
                "audible_ms": 0.0, "samples": 0}
    samples = struct.unpack("<%dh" % count, raw[: count * 2])
    peak = max(abs(s) for s in samples)
    # RMS по кадрам: берём каждый второй отсчёт (моно-оценка)
    mono = samples[::2]
    acc = sum(float(s) * s for s in mono) / max(1, len(mono))
    rms = math.sqrt(acc)
    onset = None
    run = 0
    for idx, s in enumerate(samples):
        if abs(s) >= SILENCE_THRESHOLD:
            run += 1
            if run >= MIN_RUN:
                onset = (idx - run + 1) / CHANNELS / RATE * 1000.0
                break
        else:
            run = 0
    last = None
    run = 0
    for idx in range(len(samples) - 1, -1, -1):
        if abs(samples[idx]) >= SILENCE_THRESHOLD:
            run += 1
            if run >= MIN_RUN:
                last = (idx + 1) / CHANNELS / RATE * 1000.0
                break
        else:
            run = 0
    audible = (last - onset) if (onset is not None and last is not None) else 0.0

    def db(value: float) -> Optional[float]:
        if value <= 0:
            return None
        return round(20.0 * math.log10(value / 32768.0), 1)

    return {
        "peak_db": db(peak),
        "rms_db": db(rms),
        "onset_ms": round(onset, 0) if onset is not None else None,
        "audible_ms": round(audible, 0),
        "samples": count,
    }


def play_commands(path: Path, cfg, modes: List[str]) -> dict:
    commands = {}
    if "plain" in modes:
        commands["plain"] = ["paplay", str(path)]
    if "simple" in modes:
        commands["simple"] = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", str(path), "-f", "pulse", "default",
        ]
    if "prod" in modes:
        try:
            from radio.tts import build_play_command
        except Exception as exc:  # noqa: BLE001
            print("!! не удалось взять прод-команду:", exc)
        else:
            commands["prod"] = build_play_command(
                "ffmpeg", path,
                getattr(cfg.audio, "player_volume", None),
                getattr(cfg.audio, "sink", None),
                getattr(cfg.audio, "play_pad_ms", None),
                getattr(cfg.audio, "play_fade_ms", None),
            )
    return commands


def verdict(info: dict, measured: dict) -> str:
    peak = measured.get("peak_db")
    if peak is None or peak < -50:
        return "ТИШИНА"
    duration_ms = (info.get("duration") or 0) * 1000.0
    audible = measured.get("audible_ms") or 0.0
    onset = measured.get("onset_ms") or 0.0
    if duration_ms and audible and audible < 0.85 * duration_ms:
        return "ОБРЕЗАНО (слышно %.0f из %.0f мс)" % (audible, duration_ms)
    if onset >= 400:
        return "СТАРТ +%.0f мс" % onset
    return "ok"


def run_file(path: Path, cfg, modes: List[str], volume: Optional[int],
             timeout: float, capture_dir: Path, gap: float) -> List[tuple]:
    info = probe_file(path)
    rows = []
    for name, command in play_commands(path, cfg, modes).items():
        raw_path = capture_dir / ("probe_%s.raw" % name)
        cap = Capture(raw_path)
        cap.start()
        started = time.monotonic()
        rc = -1
        err = ""
        try:
            proc = subprocess.run(command, capture_output=True, timeout=timeout)
            rc = proc.returncode
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        except subprocess.TimeoutExpired:
            err = "TIMEOUT"
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:120]
        played = time.monotonic() - started
        time.sleep(0.15)
        cap.stop()
        raw = raw_path.read_bytes() if raw_path.exists() else b""
        measured = _analysis(raw)
        rows.append((name, info, rc, played, measured, err))
        try:
            raw_path.unlink()
        except Exception:
            pass
        time.sleep(gap)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Проба звука поверх MPD")
    parser.add_argument("--dir", action="append", default=None,
                        help="каталог с аудио (можно несколько)")
    parser.add_argument("--modes", default="plain,simple,prod")
    parser.add_argument("--only", default=None, help="подстрока имени файла")
    parser.add_argument("--limit", type=int, default=0, help="сколько файлов")
    parser.add_argument("--skip", type=int, default=0, help="пропустить первые N")
    parser.add_argument("--gap", type=float, default=0.8)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--volume", type=int, default=None)
    args = parser.parse_args()

    dirs = args.dir or ["data/sounds", "data/voice_cache"]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    cfg = None
    try:
        from radio.config import load_config
        cfg = load_config(os.environ.get("RADIO_CONFIG", "/home/pi/radio/config.yaml"))
    except Exception as exc:  # noqa: BLE001
        print("!! конфиг не загружен, прод-режим недоступен:", exc)

    files: List[Path] = []
    for name in dirs:
        base = Path(name)
        if not base.is_absolute():
            base = Path("/home/pi/radio") / base
        if not base.is_dir():
            print("!! нет каталога:", base)
            continue
        files += sorted(p for p in base.iterdir() if p.suffix.lower() in
                        (".mp3", ".ogg", ".opus", ".wav", ".m4a", ".flac"))
    if args.only:
        files = [p for p in files if args.only in p.name]
    if args.skip:
        files = files[args.skip:]
    if args.limit:
        files = files[: args.limit]

    capture_dir = Path(tempfile.mkdtemp(prefix="voice_probe_"))
    print("файлов:", len(files), "| режимы:", modes, "| захват:", capture_dir)
    print("-" * 110)
    failures = 0
    for path in files:
        if args.volume is not None:
            os.environ["PROBE_VOLUME"] = str(args.volume)
        print("▶ %s" % path.name, flush=True)
        for name, info, rc, played, measured, err in run_file(
            path, cfg, modes, args.volume, args.timeout, capture_dir, args.gap
        ):
            dur = info.get("duration")
            mark = verdict(info, measured)
            if mark != "ok":
                failures += 1
            print(
                "   %-7s rc=%-3s файл=%5s с | играл %4.1f с | onset=%5s мс | "
                "слышно %5s мс | пик %5s dB | RMS %5s dB | %s%s"
                % (
                    name, rc,
                    ("%.2f" % dur) if dur else "?",
                    played,
                    measured.get("onset_ms"),
                    measured.get("audible_ms"),
                    measured.get("peak_db"),
                    measured.get("rms_db"),
                    mark,
                    (" | " + err) if err and mark != "ok" else "",
                ),
                flush=True,
            )
    print("-" * 110)
    print("итого файлов: %d, проблемных проигрываний: %d" % (len(files), failures))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
