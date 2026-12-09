"""Аппаратный усилитель voiceHAT (best-effort, никогда не падает).

После загрузки Raspberry Pi звук бывает ТИХИМ даже при исправном ALSA/PulseAudio:
усилитель AIY voiceHAT остаётся ВЫКЛЮЧЕННЫМ. Драйвер ``googlevoicehat-codec``
включает его только на ALSA PCM trigger ``START``/``RESUME``/``PAUSE_RELEASE``,
а PulseAudio держит PCM открытым (``state: RUNNING``) - поэтому последующие
проигрывания (приветствие, MPD) DAI не перезапускают, и усилитель молчит.

Пин SDMODE усилителя - GPIO16. Пользователь ``pi`` в группе ``gpio``, поэтому
``raspi-gpio`` работает без sudo:

- ``raspi-gpio get 16`` → ``GPIO 16: level=0 fsel=1 func=OUTPUT``;
- ``raspi-gpio set 16 op dh`` - включить, ``dl`` - выключить.

Fallback, если пин не помог: форсировать свежий PCM STOP→START
(``mpd.stop(); пауза; mpd.play()``) - тогда драйвер включит усилитель сам.
Перезапуск выполняется под замком MPD и с backoff: после неудачи следующая
попытка не раньше 30, 60, 120 ... 600 с (иначе трек рвался бы каждые 30 с).

Все вызовы best-effort: ошибки логируются, наружу не пробрасываются.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, List, Optional

log = logging.getLogger(__name__)

#: Пин SDMODE усилителя voiceHAT по умолчанию.
DEFAULT_AMP_PIN = 16

#: Таймаут внешних команд, сек.
_COMMAND_TIMEOUT = 5.0

#: Пауза между PCM STOP и START при форсировании свежего потока, сек.
_CYCLE_DELAY = 2.0

#: База и потолок backoff между перезапусками PCM, сек: 30, 60, 120 ... 600.
CYCLE_BACKOFF_BASE = 30.0
CYCLE_BACKOFF_MAX = 600.0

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

    Строки вида `` 0 [sndrpigooglevoi]: RPi-simple - ...`` - берём номер и
    короткое имя в скобках, сравниваем подсказки подстрокой без учёта регистра.
    Карта не обязана быть нулевой: если voiceHAT собралась как card1 - вернём 1.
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
    except Exception:  # noqa: BLE001 - нет файла/прав - карты нет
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
    except Exception as exc:  # noqa: BLE001 - нет команды/таймаут - не критично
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


class AmpBackoff:
    """Память о неудачных перезапусках PCM (STOP→START) и их backoff.

    Усилитель может не подтвердиться даже после перезапуска потока; без
    памяти об этом каждый следующий вызов ``ensure_amp`` снова останавливал
    бы и перезапускал трек (на Pi - заметный рывок каждые 30 с). После
    неудачи следующая ПОПЫТКА ПЕРЕЗАПУСКА разрешена не раньше ``30, 60, 120
    ... 600`` секунд; успех сбрасывает счётчик.

    ``clock`` инъектируется для тестов (по умолчанию ``time.monotonic``).
    """

    def __init__(
        self,
        base: float = CYCLE_BACKOFF_BASE,
        maximum: float = CYCLE_BACKOFF_MAX,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._base = max(0.0, float(base))
        self._maximum = max(self._base, float(maximum))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self.failures = 0
        self._next_allowed = 0.0

    def cooldown(self) -> float:
        """Текущая (по числу неудач) пауза до следующей попытки, сек."""
        with self._lock:
            if self.failures <= 0:
                return 0.0
            return min(
                self._maximum, self._base * (2 ** (self.failures - 1))
            )

    def allow(self) -> bool:
        """Можно ли сейчас пробовать перезапуск PCM."""
        with self._lock:
            return self._clock() >= self._next_allowed

    def note_failure(self) -> float:
        """Учитывает неудачу и возвращает паузу до следующей попытки, сек."""
        with self._lock:
            self.failures += 1
            delay = min(
                self._maximum, self._base * (2 ** (self.failures - 1))
            )
            self._next_allowed = self._clock() + delay
            return delay

    def note_success(self) -> None:
        """Сбрасывает счётчик неудач (усилитель подтверждён)."""
        with self._lock:
            self.failures = 0
            self._next_allowed = 0.0


class AmpReport:
    """Результат :func:`ensure_amp_report`: подтверждён ли усилитель и был ли цикл."""

    __slots__ = ("ok", "cycled", "attempts")

    def __init__(self, ok: bool, cycled: bool = False, attempts: int = 0) -> None:
        self.ok = bool(ok)
        self.cycled = bool(cycled)
        self.attempts = int(attempts)

    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:  # pragma: no cover - только для отладки
        return (
            f"AmpReport(ok={self.ok}, cycled={self.cycled}, "
            f"attempts={self.attempts})"
        )


#: Общий backoff процесса (radio-init, radio-gpio/веб-поток).
_CYCLE_BACKOFF = AmpBackoff()


def _mpd_cycle_context(mpd: Any) -> Any:
    """Замок MPD на составную операцию STOP→пауза→START.

    ``python-mpd2`` не потокобезопасен, а ``ensure_amp`` может сработать
    одновременно с пользовательским запросом (next/pause/play). Если у
    клиента нет ``locked`` (тестовая заглушка), работаем без замка.
    """
    locked = getattr(mpd, "locked", None)
    if callable(locked):
        return locked()
    return nullcontext()


def ensure_amp(
    pin: int = DEFAULT_AMP_PIN,
    *,
    mpd: Any = None,
    cycle_when_playing: bool = True,
    runner: Optional[Callable[[List[str]], Any]] = None,
    card_present: Optional[Callable[[], bool]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    backoff: Optional[AmpBackoff] = None,
) -> bool:
    """Best-effort включает усилитель; ``True`` - если пин в итоге ON.

    Совместимая обёртка над :func:`ensure_amp_report` (тот же результат в
    виде ``bool``). Признак «PCM перезапускали» доступен вызывающему через
    ``report.cycled`` у :func:`ensure_amp_report`, поэтому повторный цикл
    можно не делать.
    """
    return ensure_amp_report(
        pin,
        mpd=mpd,
        cycle_when_playing=cycle_when_playing,
        runner=runner,
        card_present=card_present,
        sleep=sleep,
        backoff=backoff,
    ).ok


def ensure_amp_report(
    pin: int = DEFAULT_AMP_PIN,
    *,
    mpd: Any = None,
    cycle_when_playing: bool = True,
    runner: Optional[Callable[[List[str]], Any]] = None,
    card_present: Optional[Callable[[], bool]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    backoff: Optional[AmpBackoff] = None,
) -> AmpReport:
    """Best-effort включает усилитель и сообщает, перезапускался ли PCM.

    - нет ALSA-карты → ``ok=False`` (backoff не трогаем);
    - пин уже ON → ``ok=True``, счётчик неудач сбрасывается;
    - иначе включаем пин; если не помогло и MPD играет - под замком MPD
      форсируем свежий PCM ``stop(); пауза; play()`` (не чаще разрешённого
      backoff'ом), затем читаем пин снова;
    - неудачный перезапуск увеличивает backoff (30→60→...→600 с) и пишет
      WARNING с номером попытки; успех сбрасывает счётчик.

    ``runner``/``card_present``/``sleep``/``backoff`` инъектируемы для
    тестов. Исключений не поднимает.
    """
    run = runner or _run
    has_card = card_present or _card_present
    delay = sleep or time.sleep
    state = backoff or _CYCLE_BACKOFF
    cycled = False
    try:
        if not has_card():
            return AmpReport(False, False, state.failures)
        if read_amp_level(pin, runner=run) == 1:
            state.note_success()
            return AmpReport(True, False, state.failures)
        set_amp(pin, True, runner=run)
        level = read_amp_level(pin, runner=run)
        if level == 1:
            state.note_success()
            return AmpReport(True, False, state.failures)
        if cycle_when_playing and _mpd_playing_with_song(mpd):
            if not state.allow():
                log.debug(
                    "amp: перезапуск PCM на паузе (backoff после %d неудач)",
                    state.failures,
                )
                return AmpReport(False, False, state.failures)
            # Составная операция целиком под замком MPD: пользовательский
            # next/pause/play не должен вклиниться между stop и play.
            with _mpd_cycle_context(mpd):
                try:
                    mpd.stop()
                except Exception:  # noqa: BLE001
                    log.debug("amp: mpd.stop не удался", exc_info=True)
                delay(_CYCLE_DELAY)
                try:
                    mpd.play()
                except Exception:  # noqa: BLE001
                    log.debug("amp: mpd.play не удался", exc_info=True)
            cycled = True
            level = read_amp_level(pin, runner=run)
        if level == 1:
            state.note_success()
            return AmpReport(True, cycled, state.failures)
        if cycled:
            pause = state.note_failure()
            log.warning(
                "amp: усилитель не подтвердился после перезапуска PCM "
                "(попытка %d), следующая не раньше %.0f с",
                state.failures,
                pause,
            )
        return AmpReport(False, cycled, state.failures)
    except Exception as exc:  # noqa: BLE001 - best-effort
        log.debug("amp: проверка усилителя не удалась: %s", exc)
        return AmpReport(False, cycled, state.failures)
