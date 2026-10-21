"""Аудио-сессия объявления: «объявление → пауза/duck → игра»."""

from __future__ import annotations

from typing import Any, Optional


class _NoDuck:
    """Пустой контекст: игрок не умеет ducking (тесты, фолбэки)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class AudioSession:
    """Обёртка объявления: announcer → pauser → проигрывание с ducking'ом.

    Никакой сериализации/очереди нет: параллельные сэмплы разрешены, а
    корректность общего приглушения обеспечивает :class:`SharedDuck` внутри
    ``player.play_file(duck=True)``.
    """

    def __init__(self, player: Any, pauser: Any, announcer: Any) -> None:
        self._player = player
        self._pauser = pauser
        self._announcer = announcer

    @property
    def is_announcing(self) -> bool:
        """True, пока идёт объявление (для LED)."""
        return bool(self._announcer.active)

    def ducked(self):
        """Контекст общего приглушения музыки (для писка поверх эфира).

        Писк идёт в отдельный поток, но voiceHAT не смешивает два sink-input:
        пока музыка звучит на своей громкости, появление писка даёт провал
        ~0.5 с. Поэтому на время писка музыку приглушаем так же, как на
        объявлении, — провал становится неслышимым.
        """
        ducked = getattr(self._player, "ducked", None)
        if ducked is None:
            return _NoDuck()
        return ducked()

    def speak(self, path: Any, volume: Optional[int] = None) -> None:
        """Озвучивает готовый файл: пауза (если плейлист), ducking, игра."""
        self._play(path, volume)

    def play_sample(self, path: Any, volume: Optional[int] = None) -> None:
        """Играет звуковой образец как объявление (та же обёртка)."""
        self._play(path, volume)

    def _play(self, path: Any, volume: Optional[int]) -> None:
        with self._announcer:
            with self._pauser:
                self._player.play_file(path, duck=True, volume=volume)
