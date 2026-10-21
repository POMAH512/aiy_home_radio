"""Единый пульт PulseAudio: поиск sink-input MPD, чтение/запись громкости.

Все обращения к ``pactl`` идут через переданный ``run`` — это шов для тестов
(в :class:`radio.tts.TTS` им служит ``TTS._run_mixer`` с форсированной локалью
``C``). Собственный subprocess здесь не создаётся.
"""

from __future__ import annotations

import logging
import subprocess
from typing import Any, Callable, Optional

from .pulse import _VOLUME_RE, parse_sink_input_index, parse_sink_input_volume

log = logging.getLogger(__name__)


class PulseMixer:
    """Обёртка над pactl: поиск sink-input MPD, чтение/запись громкости."""

    def __init__(self, run: Callable[..., Any], duck_input_name: str = "") -> None:
        #: ``run(args, timeout=5.0)`` → объект с ``stdout`` (как ``subprocess.run``).
        self._run = run
        self.duck_input_name = (duck_input_name or "").strip()

    def find_sink_input(self) -> Optional[int]:
        """Индекс sink-input с ``application.name == duck_input_name`` или ``None``.

        ``None`` — MPD сейчас ничего не отдаёт (нет sink-input): приглушать
        нечего, это не ошибка.
        """
        if not self.duck_input_name:
            return None
        try:
            result = self._run(["list", "sink-inputs"])
        except (OSError, subprocess.SubprocessError):
            return None
        return parse_sink_input_index(
            getattr(result, "stdout", "") or "", self.duck_input_name
        )

    def get_volume(self, index: int) -> Optional[int]:
        """Текущая громкость sink-input в процентах или ``None`` при неудаче.

        Основной путь — разбор ``pactl list sink-inputs`` (одна команда, без
        лишнего round-trip). ``pactl get-sink-input-volume`` есть не во всех
        версиях PA (в 12.2 нет: ``No valid command specified.``), поэтому он —
        только последний резерв. Метод НИКОГДА не поднимает исключений.
        """
        try:
            result = self._run(["list", "sink-inputs"])
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None:
            volume = parse_sink_input_volume(
                getattr(result, "stdout", "") or "", index
            )
            if volume is not None:
                return volume
        # Последний резерв: команда есть только в новых PA; на 12.2 не сработает.
        try:
            fallback = self._run(["get-sink-input-volume", str(index)])
        except (OSError, subprocess.SubprocessError):
            return None
        output = (getattr(fallback, "stdout", "") or "").strip()
        if not output or "No valid command specified" in output:
            return None
        match = _VOLUME_RE.search(output)
        return int(match.group(1)) if match else None

    def set_volume(self, index: int, percent: int) -> bool:
        """Устанавливает громкость sink-input в процентах (кламп 0..150).

        Возвращает ``True`` только при успешном коде возврата ``pactl``.
        Ненулевой код или исключение — ``False`` и WARNING с ``stderr``:
        вызывающий (ducking) обязан увидеть отказ, а не считать его успехом.
        """
        level = max(0, min(150, int(percent)))
        try:
            result = self._run(
                ["set-sink-input-volume", str(index), f"{level}%"]
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning(
                "Не удалось изменить громкость sink-input %s: %s", index, exc
            )
            return False
        code = getattr(result, "returncode", 0)
        if code:
            stderr = str(getattr(result, "stderr", "") or "").strip()
            log.warning(
                "Не удалось изменить громкость sink-input %s (код %s): %s",
                index,
                code,
                stderr,
            )
            return False
        return True
