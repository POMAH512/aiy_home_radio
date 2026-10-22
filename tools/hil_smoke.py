"""HIL-смоук: проверка живого радио без разрушительных действий.

Читает состояние подсистем и отвечает на вопрос «устройство в порядке?»:
юниты, MPD, громкость в PulseAudio, усилитель, геоданные, HTTP-погода.
Кнопку и выключение не трогает (это отдельные ручные проверки).

Запуск на Pi::

    .venv/bin/python tools/hil_smoke.py            # человеку
    .venv/bin/python tools/hil_smoke.py --json     # машине
    .venv/bin/python tools/hil_smoke.py --out report.json

Код возврата: 0 — все проверки ok, 1 — есть failed, 2 — нет ни одной проверки
(например, запущено не на Pi).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

#: Юниты, которые должны быть активны (radio-init — oneshot, он уже вышел).
REQUIRED_UNITS = ("radio-web", "radio-mpd", "radio-gpio", "radio-audio-init")
#: Имя sink-input MPD в PulseAudio.
MPD_STREAM_NAME = "Music Player Daemon"
#: Пин усилителя voiceHAT (SDMODE); level=1 — включён.
AMP_PIN = 16
GEO_FILE = Path("/home/pi/geo.json")
API_URL = "http://127.0.0.1:8083/api/weather"

Runner = Callable[..., Tuple[int, str, str]]


def run_command(
    args: Sequence[str], timeout: float = 10.0, env: Optional[Dict[str, str]] = None
) -> Tuple[int, str, str]:
    """Запускает команду; отсутствующий бинарник -> rc=127, без исключения."""
    base_env = dict(os.environ)
    if env:
        base_env.update(env)
    try:
        result = subprocess.run(
            list(args), capture_output=True, text=True, timeout=timeout, env=base_env
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 125, "", str(exc)
    return result.returncode, result.stdout or "", result.stderr or ""


def _pactl(*args: str, run: Runner = run_command) -> Tuple[int, str, str]:
    """pactl с принудительной локалью C: парсеры видят ``Sink Input #``."""
    return run(["pactl", *args], env={"LC_ALL": "C", "LANG": "C"})


def parse_mpd_stream(text: str) -> Optional[Dict[str, Any]]:
    """Sink-input MPD: ``{"index": int, "volume": int|None}`` или ``None``."""
    index: Optional[int] = None
    for block in re.split(r"(?m)^Sink Input #", text):
        if MPD_STREAM_NAME not in block:
            continue
        match = re.match(r"(\d+)", block)
        if not match:
            continue
        index = int(match.group(1))
        volume = None
        for line in block.splitlines():
            if line.strip().startswith("Volume:"):
                percent = re.search(r"(\d+)%", line)
                if percent:
                    volume = int(percent.group(1))
                break
        return {"index": index, "volume": volume}
    return None


def parse_mpc_status(text: str) -> Dict[str, Any]:
    """Разбирает ``mpc status``: state, volume, song."""
    state = "unknown"
    volume = -1
    song = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and "]" in line:
            state = line[1 : line.index("]")]
            continue
        match = re.search(r"volume:\s*(\d+)%", line)
        if match:
            volume = int(match.group(1))
        if line and not line.startswith(("volume:", "repeat:", "random:", "single:", "consume:")):
            if not line.startswith("["):
                song = line
    return {"state": state, "volume": volume, "song": song}


def parse_amp_level(text: str) -> Optional[int]:
    """``raspi-gpio get 16`` -> ``level=N``."""
    match = re.search(r"level=(\d+)", text)
    return int(match.group(1)) if match else None


def _check(name: str, ok: bool, detail: str) -> Dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def check_units(run: Runner = run_command) -> Dict[str, Any]:
    rc, out, err = run(["systemctl", "--user", "is-active", *REQUIRED_UNITS])
    lines = (out or "").strip().split()
    by_unit = dict(zip(REQUIRED_UNITS, lines)) if lines else {}
    inactive = [unit for unit in REQUIRED_UNITS if by_unit.get(unit) != "active"]
    detail = ", ".join(f"{unit}={by_unit.get(unit, '?')}" for unit in REQUIRED_UNITS)
    if rc != 0 and not lines:
        detail = (err or "systemctl недоступен").strip()[:160]
        return _check("units", False, detail)
    return _check("units", not inactive, detail)


def check_mpd(run: Runner = run_command) -> Dict[str, Any]:
    rc, out, err = run(["mpc", "status"])
    if rc != 0:
        return _check("mpd", False, (err or "mpc status не выполнился").strip()[:160])
    status = parse_mpc_status(out)
    return _check(
        "mpd",
        status["state"] in ("playing", "paused", "stop"),
        f"state={status['state']} volume={status['volume']}% "
        f"song={status['song'][:60] or '-'}",
    )


def check_sink(run: Runner = run_command) -> Dict[str, Any]:
    rc, out, err = _pactl("list", "sinks", run=run)
    if rc != 0:
        return _check("sink", False, (err or "pactl list sinks").strip()[:160])
    muted = "Mute: yes" in out
    volume = None
    match = re.search(r"(?m)^\s*Volume:.*?(\d+)%", out)
    if match:
        volume = int(match.group(1))
    name = None
    match = re.search(r"(?m)^\s*Name:\s*(\S+)", out)
    if match:
        name = match.group(1)
    return _check(
        "sink",
        bool(name) and not muted and (volume or 0) > 0,
        f"name={name or '?'} volume={volume if volume is not None else '?'}% "
        f"mute={'yes' if muted else 'no'}",
    )


def check_stream(mpd_volume: int, run: Runner = run_command) -> Dict[str, Any]:
    """Главная регрессия 22.10.2026: поток MPD на 0% при ненулевой ручке."""
    rc, out, err = _pactl("list", "sink-inputs", run=run)
    if rc != 0:
        return _check("stream", False, (err or "pactl list sink-inputs").strip()[:160])
    stream = parse_mpd_stream(out)
    if stream is None:
        return _check("stream", True, "потока MPD нет (музыка не играет)")
    volume = stream["volume"]
    if volume is None:
        return _check("stream", True, f"#{stream['index']}: громкость не прочитана")
    silent = volume == 0 and mpd_volume > 0
    return _check(
        "stream",
        not silent,
        f"#{stream['index']}: stream={volume}% при mpc={mpd_volume}%"
        + (" — музыка играет в тишину" if silent else ""),
    )


def check_amp(run: Runner = run_command) -> Dict[str, Any]:
    rc, out, err = run(["raspi-gpio", "get", str(AMP_PIN)])
    if rc != 0:
        return _check("amp", False, (err or "raspi-gpio недоступен").strip()[:160])
    level = parse_amp_level(out)
    return _check("amp", level == 1, f"GPIO{AMP_PIN} level={level}")


def check_geo(run: Runner = run_command) -> Dict[str, Any]:
    if not GEO_FILE.is_file():
        return _check("geo", False, f"нет {GEO_FILE}")
    try:
        data = json.loads(GEO_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _check("geo", False, f"битый geo.json: {exc}")
    coords = data.get("coordinates") or {}
    lat = coords.get("lat", data.get("latitude"))
    lon = coords.get("lon", data.get("longitude"))
    city = data.get("city")
    age = None
    stamp = data.get("timestamp")
    if isinstance(stamp, str):
        try:
            parsed = time.strptime(stamp, "%Y-%m-%dT%H:%M:%S")
            age = time.time() - time.mktime(parsed)
        except ValueError:
            age = None
    ok = lat is not None and lon is not None
    detail = f"city={city or '?'} coords={lat},{lon}"
    if age is not None:
        detail += f" age={age / 3600.0:.1f}ч"
    return _check("geo", ok, detail)


def check_api(timeout: float = 10.0) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(API_URL, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - любая ошибка = проверка не прошла
        return _check("api_weather", False, f"{API_URL}: {exc}"[:160])
    text = str(payload.get("text") or "")
    return _check(
        "api_weather",
        bool(payload.get("ok")) and bool(text),
        f"{len(text)} символов, city={payload.get('city') or '-'}",
    )


def collect(run: Runner = run_command) -> Dict[str, Any]:
    """Выполняет все проверки и собирает отчёт."""
    checks: List[Dict[str, Any]] = [check_units(run)]
    mpd = check_mpd(run)
    checks.append(mpd)
    checks.append(check_sink(run))
    mpd_volume = 0
    match = re.search(r"volume=(-?\d+)%", mpd["detail"])
    if match:
        mpd_volume = int(match.group(1))
    checks.append(check_stream(mpd_volume, run))
    checks.append(check_amp(run))
    checks.append(check_geo(run))
    checks.append(check_api())
    failed = [item for item in checks if not item["ok"]]
    return {
        "ok": not failed,
        "checks": checks,
        "summary": {
            "total": len(checks),
            "passed": len(checks) - len(failed),
            "failed": len(failed),
        },
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _print_human(report: Dict[str, Any]) -> None:
    for item in report["checks"]:
        mark = "OK  " if item["ok"] else "FAIL"
        print(f"{mark} {item['name']:<12} {item['detail']}")
    summary = report["summary"]
    print(
        f"\n{summary['passed']}/{summary['total']} проверок ok"
        + ("" if report["ok"] else ", есть ошибки")
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hil_smoke.py",
        description="HIL-смоук радио: юниты, MPD, громкость, усилитель, гео, API.",
    )
    parser.add_argument("--json", action="store_true", help="только JSON")
    parser.add_argument("--out", default=None, metavar="ФАЙЛ", help="сохранить отчёт")
    args = parser.parse_args(argv)

    report = collect()
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
