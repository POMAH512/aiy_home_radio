"""Аппаратный усилитель voiceHAT (best-effort, никогда не падает).

После загрузки Raspberry Pi звук бывает ТИХИМ даже при исправном ALSA/PulseAudio:
усилитель AIY voiceHAT остаётся ВЫКЛЮЧЕННЫМ. Драйвер ``googlevoicehat-codec``
включает его только на ALSA PCM trigger ``START``/``RESUME``/``PAUSE_RELEASE``,
а PulseAudio держит PCM открытым (``state: RUNNING``) — поэтому последующие
проигрывания (приветствие, MPD) DAI не перезапускают, и усилитель молчит.

Пин SDMODE усилителя — GPIO16. Пользователь ``pi`` в группе ``gpio``, поэтому
``raspi-gpio`` работает без sudo:

- ``raspi-gpio get 16`` → ``GPIO 16: level=0 fsel=1 func=OUTPUT``;
- ``raspi-gpio set 16 op dh`` — включить, ``dl`` — выключить.

Fallback, если пин не помог: форсировать свежий PCM STOP→START
(``mpd.stop(); пауза; mpd.play()``) — тогда драйвер включит усилитель сам.

Все вызовы best-effort: ошибки логируются, наружу не пробрасываются.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, List, Optional

log = logging.getLogger(__name__)

#: Пин SDMODE усилителя voiceHAT по умолчанию.
DEFAULT_AMP_PIN = 16

#: Таймаут внешних команд, сек.
_COMMAND_TIMEOUT = 5.0

#: ``level=N`` в выводе ``raspi-gpio get``.
_LEVEL_RE = re.compile(r"level=(\d+)")

#: Строка карты в ``/proc/asound/cards``: `` 0 [sndrpigooglevoi]: RPi-simple - ...``.
_CARD_RE = re.compile(r"\s*(\d+)\s*\[([^\]]+)\]")

#: Подсказки имени карты voiceHAT (kernel shortname из ``/proc/asound/cards``).
DEFAULT_CARD_HINTS = ("sndrpigooglevoi", "googlevoicehat")

#: Файл со списком ALSA-карт.
CARDS_PATH = Path("/proc/asound/cards")


def _run(args: List[str]) -> Any:
    """Системный запуск команды (захват вывода, ограниченный таймаут)."""
    return subprocess.run(
        args, capture_output=True, text=True, timeout=_COMMAND_TIMEOUT
    )


def parse_card_index(
    text: str, name_hints: Optional[List[str]] = None
) -> Optional[int]:
    """Индекс ALSA-карты voiceHAT в ``/proc/asound/cards`` (или ``None``).

    Строки вида `` 0 [sndrpigooglevoi]: RPi-simple - ...`` — берём номер и
    короткое имя в скобках, сравниваем подсказки подстрокой без учёта регистра.
    Карта не обязана быть нулевой: если voiceHAT собралась как card1 — вернём 1.
    """
    hints = [h.lower() for h in (name_hints or DEFAULT_CARD_HINTS) if h]
    for line in (text or "").splitlines():
        match = _CARD_RE.match(line)
        if not match:
            continue
        index = int(match.group(1))
        name = match.group(2).strip().lower()
        if any(hint in name for hint in hints):
            return index
    return None


def card_index_by_name(
    name_hints: Optional[List[str]] = None,
    *,
    cards_path: Optional[Any] = None,
    reader: Optional[Callable[[], str]] = None,
) -> Optional[int]:
    """Индекс ALSA-карты voiceHAT по имени (по умолчанию ``/proc/asound/cards``).

    ``reader``/``cards_path`` инъектируемы для тестов. Любая ошибка → ``None``.
    """
    try:
        if reader is not None:
            text = reader()
        else:
            text = Path(cards_path or CARDS_PATH).read_text(
                encoding="utf-8", errors="replace"
            )
    except Exception:  # noqa: BLE001 - нет файла/прав — карты нет
        return None
    return parse_card_index(text, name_hints)


def _card_present() -> bool:
    """Собрана ли ALSA-карта voiceHAT (по имени в ``/proc/asound/cards``).

    НЕ привязываемся к ``card0``: карта может собраться как card1, тогда проверка
    по жёсткому ``/proc/asound/card0`` молча возвращала бы ``False`` и усилитель
    оставался бы выключенным.
    """
    return card_index_by_name() is not None


def read_amp_level(
    pin: int = DEFAULT_AMP_PIN,
    *,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> Optional[int]:
    """Уровень пина усилителя (``level=N``) или ``None`` при любой неудаче."""
    run = runner or _run
    try:
        result = run(["raspi-gpio", "get", str(int(pin))])
    except Exception as exc:  # noqa: BLE001 - нет команды/таймаут — не критично
        log.debug("amp: raspi-gpio get не удался: %s", exc)
        return None
    match = _LEVEL_RE.search(getattr(result, "stdout", "") or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def set_amp(
    pin: int = DEFAULT_AMP_PIN,
    on: bool = True,
    *,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> bool:
    """Включает/выключает усилитель (``set <pin> op dh``/``dl``); ``True`` при успехе."""
    run = runner or _run
    action = "dh" if on else "dl"
    try:
        result = run(["raspi-gpio", "set", str(int(pin)), "op", action])
    except Exception as exc:  # noqa: BLE001
        log.debug("amp: raspi-gpio set не удался: %s", exc)
        return False
    return int(getattr(result, "returncode", 0) or 0) == 0


def _mpd_playing_with_song(mpd: Any) -> bool:
    """Играет ли MPD и есть ли текущий трек (совместимо с разными клиентами)."""
    if mpd is None:
        return False
    state: Optional[str] = None
    current: Any = None
    try:
        if hasattr(mpd, "status"):
            state = (mpd.status() or {}).get("state")
        elif callable(getattr(mpd, "state", None)):
            state = mpd.state()
    except Exception:  # noqa: BLE001
        state = None
    try:
        if hasattr(mpd, "current"):
            current = mpd.current() or {}
        elif hasattr(mpd, "currentsong"):
            current = mpd.currentsong() or {}
    except Exception:  # noqa: BLE001
        current = {}
    has_song = bool(str((current or {}).get("file") or ""))
    return state == "play" and has_song


def ensure_amp(
    pin: int = DEFAULT_AMP_PIN,
    *,
    mpd: Any = None,
    cycle_when_playing: bool = True,
    runner: Optional[Callable[[List[str]], Any]] = None,
    card_present: Optional[Callable[[], bool]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> bool:
    """Best-effort включает усилитель; ``True`` — если пин в итоге ON.

    - нет ALSA-карты → ``False``;
    - пин уже ON → ``True`` (ничего не делаем);
    - иначе включаем пин; если не помогло и MPD играет — форсируем свежий PCM
      STOP→START (``mpd.stop(); пауза; mpd.play()``), затем читаем пин снова;
      возвращаем итоговое состояние.

    ``runner``/``card_present``/``sleep`` инъектируемы для тестов. Исключений не
    поднимает.
    """
    run = runner or _run
    has_card = card_present or _card_present
    delay = sleep or time.sleep
    try:
        if not has_card():
            return False
        if read_amp_level(pin, runner=run) == 1:
            return True
        set_amp(pin, True, runner=run)
        level = read_amp_level(pin, runner=run)
        if level == 1:
            return True
        if cycle_when_playing and _mpd_playing_with_song(mpd):
            try:
                mpd.stop()
            except Exception:  # noqa: BLE001
                log.debug("amp: mpd.stop не удался", exc_info=True)
            delay(2)
            try:
                mpd.play()
            except Exception:  # noqa: BLE001
                log.debug("amp: mpd.play не удался", exc_info=True)
            level = read_amp_level(pin, runner=run)
        return level == 1
    except Exception as exc:  # noqa: BLE001 - best-effort
        log.debug("amp: проверка усилителя не удалась: %s", exc)
        return False
