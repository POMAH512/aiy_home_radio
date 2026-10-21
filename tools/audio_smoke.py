#!/usr/bin/env python3
"""Смоук-проверка аудио-цепочки на устройстве (регресс после рефакторинга).

Играет короткий тестовый сэмпл через боевой путь (``TTS.play_file``), пишет
монитор PulseAudio (``parec``) и считает:

- длительность слышимого звука (кадры 20 мс по RMS);
- число провалов (кадры тишины ВНУТРИ слышимого региона) и самый длинный;
- максимальный шаг между соседними сэмплами (щелчок на конце клипа).

Критерий успеха: звук есть, ``gaps == 0``. Код возврата 1 — провал.

Запуск на Pi::

    export XDG_RUNTIME_DIR=/run/user/$(id -u)
    cd /home/pi/radio && .venv/bin/python tools/audio_smoke.py --runs 3

Инструмент ничего не устанавливает и не меняет конфиг.
"""

from __future__ import annotations

import argparse
import math
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

RATE = 48000
CHANNELS = 2
FRAME_MS = 20
#: Порог «звук есть»/«тишина» по RMS int16 (~ -41 dBFS / -55 dBFS).
LOUD_RMS = 300
SILENT_RMS = 60


def make_tone(path: Path, seconds: float = 3.0, freq: int = 440) -> Path:
    """Готовит WAV-синус через ffmpeg (если файла ещё нет)."""
    if path.is_file() and path.stat().st_size > 1000:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}:sample_rate={RATE}",
            "-ac", str(CHANNELS), str(path),
        ],
        check=True,
        timeout=30,
    )
    return path


class Recorder(threading.Thread):
    """Пишет монитор PulseAudio в память до остановки."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self._process = subprocess.Popen(
            [
                "parec", "--format=s16le", f"--rate={RATE}",
                f"--channels={CHANNELS}", "--device=@DEFAULT_MONITOR@",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.data = b""

    def run(self) -> None:  # pragma: no cover - потоки
        chunks = []
        stream = self._process.stdout
        assert stream is not None
        while True:
            chunk = stream.read(RATE // 10 * 4)
            if not chunk:
                break
            chunks.append(chunk)
        self.data = b"".join(chunks)

    def stop(self) -> None:
        self._process.terminate()
        try:
            self._process.wait(timeout=3)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self._process.kill()
        self.join(timeout=3)


def _rms(chunk: bytes) -> float:
    """RMS куска s16le-стерео (без audioop: его убрали в Python 3.13)."""
    if not chunk:
        return 0.0
    values = struct.unpack("<%dh" % (len(chunk) // 2), chunk)
    if not values:
        return 0.0
    return math.sqrt(sum(float(value) * value for value in values) / len(values))


def analyze(raw: bytes) -> dict:
    """Геометрия записи: слышимый регион, провалы, максимальный шаг."""
    frame_bytes = int(RATE * FRAME_MS / 1000) * CHANNELS * 2
    frames = [
        _rms(raw[o:o + frame_bytes])
        for o in range(0, len(raw) - frame_bytes + 1, frame_bytes)
    ]
    loud = [i for i, rms in enumerate(frames) if rms > LOUD_RMS]
    if not loud:
        return {"audible_ms": 0, "gaps": 0, "max_gap_ms": 0, "peak_step": 0}
    first, last = loud[0], loud[-1]
    gaps = 0
    longest = run = 0
    for index in range(first, last + 1):
        if frames[index] <= SILENT_RMS:
            run += 1
            longest = max(longest, run)
        else:
            if run:
                gaps += 1
            run = 0
    peak_step = 0
    # Шаг считаем по последним ~300 мс СЛЫШИМОГО звука (щелчок — на конце клипа).
    step_from = max(0, (last - 15) * frame_bytes)
    step_to = min(len(raw), (last + 2) * frame_bytes)
    values = struct.unpack("<%dh" % ((step_to - step_from) // 2), raw[step_from:step_to])
    for i in range(0, len(values) - 4, CHANNELS):
        peak_step = max(peak_step, abs(values[i + CHANNELS] - values[i]))
    return {
        "audible_ms": (last - first + 1) * FRAME_MS,
        "gaps": gaps,
        "max_gap_ms": longest * FRAME_MS,
        "peak_step": peak_step,
    }


def run_once(tts, sample: Path, volume: int | None) -> dict:
    """Один прогон: запись 0.5 с тишины → игра → 0.4 с хвоста."""
    recorder = Recorder()
    recorder.start()
    time.sleep(0.5)
    started = time.monotonic()
    tts.play_file(sample, volume=volume)
    took = time.monotonic() - started
    time.sleep(0.4)
    recorder.stop()
    result = analyze(recorder.data)
    result["play_s"] = round(took, 2)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--sample", default="")
    parser.add_argument("--volume", type=int, default=None)
    args = parser.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from radio.config import load_config  # noqa: PLC0415 - после sys.path
    from radio.tts import TTS  # noqa: PLC0415

    base = Path(__file__).resolve().parents[1]
    config = load_config(base / "config.yaml")
    tts = TTS(config.audio, config.paths.voice_cache_dir, config.net)
    sample = Path(args.sample) if args.sample else make_tone(
        Path.home() / ".cache" / "aiy-radio" / "smoke_tone.wav"
    )
    volume = args.volume if args.volume is not None else config.audio.sample_volume

    failed = False
    for attempt in range(1, args.runs + 1):
        result = run_once(tts, sample, volume)
        bad = result["gaps"] > 0 or result["audible_ms"] < 500
        failed = failed or bad
        print(
            "run %d: audible=%dms gaps=%d max_gap=%dms peak_step=%d play=%.2fs%s"
            % (
                attempt,
                result["audible_ms"],
                result["gaps"],
                result["max_gap_ms"],
                result["peak_step"],
                result["play_s"],
                "  <<< FAIL" if bad else "",
            )
        )
        time.sleep(0.8)
    print("RESULT: %s" % ("FAIL" if failed else "OK"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
